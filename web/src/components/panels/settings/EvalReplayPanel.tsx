import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Activity,
  CheckCircle2,
  FlaskConical,
  GitCompare,
  Loader2,
  Play,
  RefreshCw,
  Save,
  Trash2,
  XCircle,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { useApiStore } from '@/stores/apiStore'
import { extractApiError } from '@/lib/http'
import { SettingsPageShell, SettingsStickyFooter } from './SettingsPageShell'
import { SETTINGS_SECTION_META } from './settingsNavMeta'
import {
  TracingSettingsCard,
  type TracingSettingsCardHandle,
  type TracingStatusResponse,
} from './TracingSettingsCard'

function formatEvalMode(mode: string): string {
  if (mode === 'offline_golden') return '离线黄金集'
  if (mode === 'captured_replay') return '线上回放'
  return mode
}

interface EvalCaseItem {
  case_id: string
  title: string
  category: string
  bot_id: string
  bot_name: string
  source_message_id: string
  prompt: string
  expected_tools: string[]
  expected_keywords: string[]
  baseline_metrics: Record<string, any>
  created_at: string
}

interface EvalRunSummary {
  run_id: string
  mode: string
  model_label: string
  total: number
  passed: number
  failed: number
  overall_score: number
  duration_ms: number
  created_at: string
  report?: {
    results?: Array<{
      id: string
      category: string
      title: string
      passed: boolean
      score: number
      duration_ms: number
      detail: string
    }>
  }
}

interface EvalComparison {
  baseline_run_id: string
  candidate_run_id: string
  baseline_score: number
  candidate_score: number
  score_delta?: number
  duration_delta_ms: number
  steps_delta: number
  regressions?: Array<{ id?: string; title?: string; detail?: string } | string>
  improvements?: Array<{ id?: string; title?: string; detail?: string } | string>
}

export interface EvalReplayPanelProps {
  initialSubTab?: 'evals' | 'tracing'
  onDirtyChange?: (dirty: boolean) => void
}

export const EvalReplayPanel: React.FC<EvalReplayPanelProps> = ({
  initialSubTab = 'evals',
  onDirtyChange,
}) => {
  const { showToast } = useApiStore()
  const [activeSubTab, setActiveSubTab] = useState<'evals' | 'tracing'>(initialSubTab)
  const [tracingStatus, setTracingStatus] = useState<TracingStatusResponse | null>(null)
  const [loadingTracing, setLoadingTracing] = useState(false)
  const [cases, setCases] = useState<EvalCaseItem[]>([])
  const [runs, setRuns] = useState<EvalRunSummary[]>([])
  const [loading, setLoading] = useState(true)
  const [forbidden, setForbidden] = useState(false)
  const [runningMode, setRunningMode] = useState<'offline_golden' | 'captured_replay' | null>(null)
  const [executionMode, setExecutionMode] = useState<'deterministic_check' | 'live_replay'>('deterministic_check')
  const [modelOverride, setModelOverride] = useState('')
  const [reasoningOverride, setReasoningOverride] = useState('')
  const [selectedCaseIds, setSelectedCaseIds] = useState<Set<string>>(new Set())
  const [activeRun, setActiveRun] = useState<EvalRunSummary | null>(null)
  const [baseRunId, setBaseRunId] = useState('')
  const [candRunId, setCandRunId] = useState('')
  const [comparison, setComparison] = useState<EvalComparison | null>(null)
  const [comparing, setComparing] = useState(false)
  const [deletingCase, setDeletingCase] = useState<EvalCaseItem | null>(null)
  const tracingRef = useRef<TracingSettingsCardHandle>(null)
  const [tracingState, setTracingState] = useState({ dirty: false, saving: false })

  const loadAll = useCallback(async () => {
    setLoading(true)
    setForbidden(false)
    try {
      const [casesRes, runsRes] = await Promise.all([
        fetch('/api/agent/evals/cases'),
        fetch('/api/agent/evals/runs'),
      ])
      if (casesRes.ok) {
        const cData = await casesRes.json()
        setCases(Array.isArray(cData.cases) ? cData.cases : [])
      }
      if (runsRes.status === 403) {
        setForbidden(true)
        setRuns([])
      } else if (runsRes.ok) {
        const rData = await runsRes.json()
        const list: EvalRunSummary[] = Array.isArray(rData.runs) ? rData.runs : []
        setRuns(list)
        if (list.length >= 2) {
          setBaseRunId((prev) => prev || list[1].run_id)
          setCandRunId((prev) => prev || list[0].run_id)
        }
      }
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '加载评测数据失败' })
    } finally {
      setLoading(false)
    }
  }, [showToast])

  useEffect(() => {
    void loadAll()
  }, [loadAll])

  const latestScore = useMemo(() => {
    if (runs.length === 0) return null
    return Math.round((runs[0].overall_score || 0) * 100)
  }, [runs])

  const handleRun = async (mode: 'offline_golden' | 'captured_replay') => {
    if (runningMode) return
    setRunningMode(mode)
    try {
      const res = await fetch('/api/agent/evals/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          mode,
          execution_mode: executionMode,
          case_ids: mode === 'captured_replay' && selectedCaseIds.size > 0 ? Array.from(selectedCaseIds) : undefined,
          model_override: modelOverride.trim() || undefined,
          reasoning_effort: reasoningOverride || undefined,
        }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '执行评测失败'))
      }
      const data = await res.json()
      const run: EvalRunSummary = data.run
      setActiveRun(run)
      showToast({
        type: run.failed === 0 ? 'success' : 'warning',
        message: `评测完成：${run.passed}/${run.total} 通过（得分 ${Math.round(run.overall_score * 100)}%）`,
      })
      await loadAll()
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '执行评测失败' })
    } finally {
      setRunningMode(null)
    }
  }

  const handleInspectRun = async (runId: string) => {
    try {
      const res = await fetch(`/api/agent/evals/runs/${encodeURIComponent(runId)}`)
      if (!res.ok) throw new Error(await extractApiError(res, '读取评测详情失败'))
      const data = await res.json()
      setActiveRun(data.run)
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '读取评测详情失败' })
    }
  }

  const handleDeleteCase = async (caseId: string) => {
    try {
      const res = await fetch(`/api/agent/evals/cases/${encodeURIComponent(caseId)}`, { method: 'DELETE' })
      if (!res.ok) throw new Error(await extractApiError(res, '删除用例失败'))
      setSelectedCaseIds((prev) => {
        const next = new Set(prev)
        next.delete(caseId)
        return next
      })
      showToast({ type: 'success', message: '已删除评测用例' })
      await loadAll()
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '删除用例失败' })
    }
  }

  const handleCompare = async () => {
    if (!baseRunId || !candRunId || comparing) return
    setComparing(true)
    try {
      const res = await fetch('/api/agent/evals/compare', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ baseline_run_id: baseRunId, candidate_run_id: candRunId }),
      })
      if (!res.ok) throw new Error(await extractApiError(res, '对比评测失败'))
      const data = await res.json()
      setComparison(data.comparison)
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '对比评测失败' })
    } finally {
      setComparing(false)
    }
  }

  const toggleCase = (caseId: string) => {
    setSelectedCaseIds((prev) => {
      const next = new Set(prev)
      if (next.has(caseId)) next.delete(caseId)
      else next.add(caseId)
      return next
    })
  }

  useEffect(() => {
    setActiveSubTab(initialSubTab)
  }, [initialSubTab])

  useEffect(() => {
    if (activeSubTab !== 'tracing') {
      onDirtyChange?.(false)
      return
    }
    let active = true
    setLoadingTracing(true)
    void fetch('/api/agent/tracing/status', { cache: 'no-store' })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (active && data && typeof data === 'object') {
          setTracingStatus(data as TracingStatusResponse)
        }
      })
      .catch(() => undefined)
      .finally(() => {
        if (active) setLoadingTracing(false)
      })
    return () => {
      active = false
    }
  }, [activeSubTab, onDirtyChange])

  useEffect(() => {
    return () => {
      onDirtyChange?.(false)
    }
  }, [onDirtyChange])

  return (
    <SettingsPageShell
      title={SETTINGS_SECTION_META.evals.label}
      description={SETTINGS_SECTION_META.evals.description}
      tabs={[
        { id: 'evals', label: '效果评测', Icon: FlaskConical },
        { id: 'tracing', label: '链路追踪', Icon: Activity },
      ]}
      activeTab={activeSubTab}
      onTabChange={(id) => setActiveSubTab(id as 'evals' | 'tracing')}
      footer={
        activeSubTab === 'tracing' && (!loadingTracing || tracingStatus) ? (
          <SettingsStickyFooter
            status={
              tracingState.saving ? (
                <span className="inline-flex items-center gap-2 text-slate-500 dark:text-slate-400">
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  正在保存链路追踪配置…
                </span>
              ) : tracingState.dirty ? (
                <span className="text-amber-700 dark:text-amber-400">链路追踪配置有未保存更改</span>
              ) : (
                <span className="text-slate-400 dark:text-slate-500">链路追踪配置已与服务端同步</span>
              )
            }
            actions={
              <>
                {tracingState.dirty && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={tracingState.saving}
                    onClick={() => tracingRef.current?.reset()}
                    className="h-8 text-xs cursor-pointer"
                  >
                    恢复
                  </Button>
                )}
                <Button
                  type="button"
                  size="sm"
                  onClick={() => void tracingRef.current?.save()}
                  disabled={tracingState.saving || !tracingState.dirty}
                  className="h-8 text-xs cursor-pointer bg-blue-600 hover:bg-blue-500 text-white"
                >
                  {tracingState.saving ? (
                    <Loader2 className="h-3.5 w-3.5 mr-1.5 animate-spin" />
                  ) : (
                    <Save className="h-3.5 w-3.5 mr-1.5" />
                  )}
                  保存链路配置
                </Button>
              </>
            }
          />
        ) : undefined
      }
    >
      <div className="space-y-5">
          {activeSubTab === 'tracing' ? (
            loadingTracing && !tracingStatus ? (
              <div className="flex items-center justify-center gap-2 py-20 text-xs text-slate-500">
                <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
                <span>正在加载链路追踪配置…</span>
              </div>
            ) : (
              <TracingSettingsCard
                ref={tracingRef}
                managedByParent
                tracingStatus={tracingStatus}
                onStatusUpdated={setTracingStatus}
                onDirtyChange={onDirtyChange}
                onStateChange={setTracingState}
              />
            )
          ) : (
          <>
          {/* Header KPI Bar */}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <Card className="border-slate-200 dark:border-slate-800 dark:bg-slate-900">
              <CardContent className="p-4">
                <div className="text-[11px] text-slate-500">已收录线上用例</div>
                <div className="mt-1 font-mono text-2xl font-bold text-slate-900 dark:text-slate-100">
                  {cases.length}
                </div>
              </CardContent>
            </Card>
            <Card className="border-slate-200 dark:border-slate-800 dark:bg-slate-900">
              <CardContent className="p-4">
                <div className="text-[11px] text-slate-500">历史评测运行次数</div>
                <div className="mt-1 font-mono text-2xl font-bold text-slate-900 dark:text-slate-100">
                  {runs.length}
                </div>
              </CardContent>
            </Card>
            <Card className="border-slate-200 dark:border-slate-800 dark:bg-slate-900">
              <CardContent className="p-4">
                <div className="text-[11px] text-slate-500">最近一次评测得分</div>
                <div className="mt-1 font-mono text-2xl font-bold text-emerald-600 dark:text-emerald-400">
                  {latestScore !== null ? `${latestScore}%` : '--'}
                </div>
              </CardContent>
            </Card>
          </div>

          {/* Runner Controls */}
          <Card className="border-slate-200 dark:border-slate-800 dark:bg-slate-900">
            <CardHeader className="px-5 pt-4 pb-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <FlaskConical className="h-4 w-4 text-blue-600 dark:text-blue-400" />
                  <div>
                    <CardTitle className="text-sm font-bold">一键回放评测控制台</CardTitle>
                    <CardDescription className="text-xs">
                      真实回放采用隔离模式：不写入会话历史，且自动拒绝需审批的高危写操作。
                    </CardDescription>
                  </div>
                </div>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => void loadAll()}
                  disabled={loading}
                  className="h-8 gap-1.5 text-xs cursor-pointer"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
                  刷新
                </Button>
              </div>
            </CardHeader>
            <CardContent className="px-5 pb-4 space-y-3">
              {forbidden && (
                <div className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-300">
                  批量执行评测与查看全局运行历史仅对管理员开放；你仍可查看与管理自己收录的用例。
                </div>
              )}

              <div className="flex flex-wrap items-center gap-2">
                <Button
                  type="button"
                  size="sm"
                  disabled={forbidden || runningMode !== null}
                  onClick={() => void handleRun('offline_golden')}
                  className="h-8 gap-1.5 bg-slate-900 text-xs text-white hover:bg-slate-800 dark:bg-slate-100 dark:text-slate-900 cursor-pointer"
                >
                  {runningMode === 'offline_golden' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
                  <span>运行离线黄金回归 (32 例)</span>
                </Button>

                <select
                  value={executionMode}
                  onChange={(e) => setExecutionMode(e.target.value as 'deterministic_check' | 'live_replay')}
                  className="h-8 rounded-md border border-slate-200 bg-white px-2.5 text-xs dark:border-slate-700 dark:bg-slate-950"
                >
                  <option value="deterministic_check">快速静态校验（不调 LLM）</option>
                  <option value="live_replay">真实模型隔离回放</option>
                </select>

                <Input
                  value={modelOverride}
                  onChange={(e) => setModelOverride(e.target.value)}
                  placeholder="可选：临时覆盖模型名"
                  className="h-8 w-44 text-xs font-mono"
                />

                <select
                  value={reasoningOverride}
                  onChange={(e) => setReasoningOverride(e.target.value)}
                  className="h-8 rounded-md border border-slate-200 bg-white px-2 text-xs dark:border-slate-700 dark:bg-slate-950"
                >
                  <option value="">思考强度：默认</option>
                  <option value="off">关闭</option>
                  <option value="low">低</option>
                  <option value="medium">中</option>
                  <option value="high">高</option>
                </select>

                <Button
                  type="button"
                  size="sm"
                  disabled={forbidden || runningMode !== null || cases.length === 0}
                  onClick={() => void handleRun('captured_replay')}
                  className="h-8 gap-1.5 bg-blue-600 text-xs text-white hover:bg-blue-700 cursor-pointer"
                >
                  {runningMode === 'captured_replay' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
                  <span>
                    回放已收录用例
                    {selectedCaseIds.size > 0 ? ` (${selectedCaseIds.size})` : ` (${cases.length})`}
                  </span>
                </Button>
              </div>
            </CardContent>
          </Card>

          {/* Captured Cases */}
          <Card className="border-slate-200 dark:border-slate-800 dark:bg-slate-900">
            <CardHeader className="px-5 pt-4 pb-3">
              <CardTitle className="text-sm font-bold">已收录线上用例 ({cases.length})</CardTitle>
              <CardDescription className="text-xs">
                在智能体对话中点击消息底部的「收录评测」即可将真实问题与工具轨迹沉淀至此。
              </CardDescription>
            </CardHeader>
            <CardContent className="px-5 pb-4">
              {cases.length === 0 ? (
                <div className="rounded-lg border border-dashed border-slate-200 py-8 text-center text-xs text-slate-400 dark:border-slate-800">
                  暂无收录用例。回到「智能助手」对话，在任意回复下点击「收录评测」即可添加。
                </div>
              ) : (
                <div className="divide-y divide-slate-100 rounded-xl border border-slate-200 dark:divide-slate-800 dark:border-slate-800">
                  {cases.map((c) => (
                    <div key={c.case_id} className="flex flex-wrap items-center justify-between gap-3 px-3.5 py-2.5 text-xs">
                      <div className="flex items-start gap-2.5 min-w-0 flex-1">
                        <input
                          type="checkbox"
                          checked={selectedCaseIds.has(c.case_id)}
                          onChange={() => toggleCase(c.case_id)}
                          className="mt-0.5 h-3.5 w-3.5 rounded border-slate-300 text-blue-600 cursor-pointer"
                        />
                        <div className="min-w-0 flex-1 space-y-0.5">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="font-semibold text-slate-900 dark:text-slate-100 truncate">{c.title}</span>
                            <Badge variant="outline" className="text-[10px]">{c.bot_name || c.bot_id}</Badge>
                            {c.expected_tools?.length > 0 && (
                              <span className="font-mono text-[10px] text-slate-400">
                                工具: {c.expected_tools.join(', ')}
                              </span>
                            )}
                          </div>
                          <div className="truncate text-[11px] text-slate-500">{c.prompt}</div>
                        </div>
                      </div>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        aria-label="删除用例"
                        onClick={() => setDeletingCase(c)}
                        className="h-7 w-7 p-0 text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/40 cursor-pointer"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                  ))}
                </div>
              )}
            </CardContent>
          </Card>

          {/* Run History & Diff */}
          {!forbidden && runs.length > 0 && (
            <Card className="border-slate-200 dark:border-slate-800 dark:bg-slate-900">
              <CardHeader className="px-5 pt-4 pb-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <CardTitle className="text-sm font-bold">评测历史与双版本对比</CardTitle>
                    <CardDescription className="text-xs">点击任意记录查看逐用例详情，或选择两条运行记录对比得分与退化项。</CardDescription>
                  </div>
                  {runs.length >= 2 && (
                    <div className="flex flex-wrap items-center gap-1.5 text-xs">
                      <select
                        value={baseRunId}
                        onChange={(e) => setBaseRunId(e.target.value)}
                        className="h-7 rounded border border-slate-200 bg-white px-2 text-[11px] font-mono dark:border-slate-700 dark:bg-slate-950"
                      >
                        {runs.map((r) => (
                          <option key={r.run_id} value={r.run_id}>
                            基线: {r.model_label} ({Math.round(r.overall_score * 100)}%)
                          </option>
                        ))}
                      </select>
                      <select
                        value={candRunId}
                        onChange={(e) => setCandRunId(e.target.value)}
                        className="h-7 rounded border border-slate-200 bg-white px-2 text-[11px] font-mono dark:border-slate-700 dark:bg-slate-950"
                      >
                        {runs.map((r) => (
                          <option key={r.run_id} value={r.run_id}>
                            对比: {r.model_label} ({Math.round(r.overall_score * 100)}%)
                          </option>
                        ))}
                      </select>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={comparing || !baseRunId || !candRunId}
                        onClick={() => void handleCompare()}
                        className="h-7 gap-1 px-2 text-[11px] cursor-pointer"
                      >
                        <GitCompare className="h-3 w-3" />
                        对比
                      </Button>
                    </div>
                  )}
                </div>
              </CardHeader>
              <CardContent className="px-5 pb-4 space-y-3">
                {comparison && (
                  <div className="rounded-xl border border-blue-200 bg-blue-50/50 p-3 text-xs dark:border-blue-900 dark:bg-blue-950/30 space-y-2">
                    <div className="flex flex-wrap items-center gap-3 font-mono">
                      <span>基线得分: {Math.round(comparison.baseline_score * 100)}%</span>
                      <span>对比得分: {Math.round(comparison.candidate_score * 100)}%</span>
                      <span>耗时Δ: {comparison.duration_delta_ms >= 0 ? '+' : ''}{comparison.duration_delta_ms}ms</span>
                      <span>步数Δ: {comparison.steps_delta >= 0 ? '+' : ''}{comparison.steps_delta}</span>
                    </div>
                    <div className="text-[11px] text-slate-600 dark:text-slate-300">
                      改善项: {comparison.improvements?.length || 0} · 退化项: {comparison.regressions?.length || 0}
                    </div>
                    {(comparison.regressions?.length || 0) > 0 && (
                      <div className="space-y-1 rounded-lg border border-rose-200 bg-rose-50/70 p-2 dark:border-rose-900/60 dark:bg-rose-950/30">
                        <div className="text-[11px] font-semibold text-rose-700 dark:text-rose-300">退化项明细</div>
                        <ul className="space-y-1 text-[11px] text-rose-700 dark:text-rose-300">
                          {comparison.regressions!.map((item, idx) => (
                            <li key={idx} className="break-all">
                              {typeof item === 'string'
                                ? item
                                : `${item.title || item.id || `用例 ${idx + 1}`}${item.detail ? `：${item.detail}` : ''}`}
                            </li>
                          ))}
                        </ul>
                      </div>
                    )}
                    {(comparison.improvements?.length || 0) > 0 && (
                      <div className="space-y-1 rounded-lg border border-emerald-200 bg-emerald-50/70 p-2 dark:border-emerald-900/60 dark:bg-emerald-950/30">
                        <div className="text-[11px] font-semibold text-emerald-700 dark:text-emerald-300">改善项明细</div>
                        <ul className="space-y-1 text-[11px] text-emerald-700 dark:text-emerald-300">
                          {comparison.improvements!.map((item, idx) => (
                            <li key={idx} className="break-all">
                              {typeof item === 'string'
                                ? item
                                : `${item.title || item.id || `用例 ${idx + 1}`}${item.detail ? `：${item.detail}` : ''}`}
                            </li>
                          ))}
                        </ul>
                      </div>
                    )}
                  </div>
                )}

                <div className="divide-y divide-slate-100 rounded-xl border border-slate-200 dark:divide-slate-800 dark:border-slate-800">
                  {runs.map((r) => (
                    <button
                      key={r.run_id}
                      type="button"
                      onClick={() => void handleInspectRun(r.run_id)}
                      className={`flex w-full flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 text-left text-xs transition-colors hover:bg-slate-50 dark:hover:bg-slate-800/50 cursor-pointer ${
                        activeRun?.run_id === r.run_id ? 'bg-blue-50/50 dark:bg-blue-950/25' : ''
                      }`}
                    >
                      <div className="flex flex-wrap items-center gap-2">
                        <Badge variant="outline" className="text-[10px]">{formatEvalMode(r.mode)}</Badge>
                        <span className="font-semibold text-slate-800 dark:text-slate-100">{r.model_label}</span>
                        <span className="font-mono text-[11px] text-slate-400">{Math.round(r.duration_ms)}ms</span>
                      </div>
                      <div className="flex items-center gap-2 font-mono text-[11px]">
                        <span className="text-emerald-600 dark:text-emerald-400">{r.passed}/{r.total}</span>
                        <span className="font-bold text-slate-900 dark:text-slate-100">
                          {Math.round(r.overall_score * 100)}%
                        </span>
                      </div>
                    </button>
                  ))}
                </div>

                {activeRun?.report?.results && (
                  <div className="space-y-1.5 pt-2">
                    <div className="text-xs font-semibold text-slate-700 dark:text-slate-200">
                      运行明细：{activeRun.model_label} ({activeRun.run_id})
                    </div>
                    <div className="max-h-72 overflow-y-auto divide-y divide-slate-100 rounded-xl border border-slate-200 dark:divide-slate-800 dark:border-slate-800">
                      {activeRun.report.results.map((item) => (
                        <div key={item.id} className="flex items-start justify-between gap-3 px-3 py-2 text-xs">
                          <div className="flex items-start gap-2 min-w-0">
                            {item.passed ? (
                              <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-600" />
                            ) : (
                              <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-rose-600" />
                            )}
                            <div className="min-w-0">
                              <div className="font-medium text-slate-800 dark:text-slate-100">{item.title}</div>
                              <div className="text-[11px] text-slate-500 break-all">{item.detail}</div>
                            </div>
                          </div>
                          <span className="shrink-0 font-mono text-[10px] text-slate-400">
                            {Math.round(item.duration_ms)}ms
                          </span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </CardContent>
            </Card>
          )}
          </>
          )}
      </div>

      {deletingCase && (
        <ConfirmationDialog
          title={`删除评测用例「${deletingCase.title}」？`}
          description="删除后将从回归用例库移除，无法恢复。"
          confirmLabel="确认删除"
          destructive
          onCancel={() => setDeletingCase(null)}
          onConfirm={() => {
            const id = deletingCase.case_id
            setDeletingCase(null)
            void handleDeleteCase(id)
          }}
        />
      )}
    </SettingsPageShell>
  )
}
