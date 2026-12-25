import { forwardRef, useCallback, useEffect, useImperativeHandle, useState } from 'react'
import { Activity, CheckCircle2, Eye, EyeOff, Loader2, Save, Trash2, Zap } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { useApiStore } from '@/stores/apiStore'
import { extractApiError } from '@/lib/http'

export interface TracingStatusResponse {
  enabled: boolean
  source?: 'database' | 'environment' | 'none'
  config?: {
    enabled: boolean
    otlp_enabled: boolean
    otlp_endpoint: string
    otlp_service_name: string
    otlp_headers_configured: boolean
    langfuse_enabled: boolean
    langfuse_host: string
    langfuse_public_key: string
    langfuse_secret_key_masked: string
    has_langfuse_secret_key: boolean
  }
  otlp: {
    enabled: boolean
    endpoint: string
    service_name: string
    headers_configured: boolean
  }
  langfuse: {
    enabled: boolean
    host: string
    credentials_configured: boolean
  }
  stats: Record<string, number>
  queue_depth: number
}

interface TracingFormState {
  enabled: boolean
  otlp_enabled: boolean
  otlp_endpoint: string
  otlp_service_name: string
  otlp_headers: string
  clear_otlp_headers: boolean
  langfuse_enabled: boolean
  langfuse_host: string
  langfuse_public_key: string
  langfuse_secret_key: string
  clear_langfuse_secret: boolean
}

function buildInitialForm(status: TracingStatusResponse | null): TracingFormState {
  const cfg = status?.config
  return {
    enabled: Boolean(cfg?.enabled ?? status?.enabled),
    otlp_enabled: Boolean(cfg?.otlp_enabled ?? status?.otlp?.enabled),
    otlp_endpoint: String(cfg?.otlp_endpoint ?? status?.otlp?.endpoint ?? ''),
    otlp_service_name: String(cfg?.otlp_service_name ?? status?.otlp?.service_name ?? 'nova-studio') || 'nova-studio',
    otlp_headers: '',
    clear_otlp_headers: false,
    langfuse_enabled: Boolean(cfg?.langfuse_enabled ?? status?.langfuse?.enabled),
    langfuse_host: String(cfg?.langfuse_host ?? status?.langfuse?.host ?? ''),
    langfuse_public_key: String(cfg?.langfuse_public_key ?? ''),
    langfuse_secret_key: '',
    clear_langfuse_secret: false,
  }
}

export interface TracingSettingsCardHandle {
  save: () => Promise<boolean>
  reset: () => void
}

export interface TracingSettingsCardProps {
  tracingStatus: TracingStatusResponse | null
  onStatusUpdated: (next: TracingStatusResponse) => void
  onDirtyChange?: (dirty: boolean) => void
  managedByParent?: boolean
  onStateChange?: (state: { dirty: boolean; saving: boolean }) => void
}

interface SinkTestResult {
  ok: boolean
  latency_ms: number
  error?: string | null
}

export const TracingSettingsCard = forwardRef<TracingSettingsCardHandle, TracingSettingsCardProps>(
  function TracingSettingsCard(
    {
      tracingStatus,
      onStatusUpdated,
      onDirtyChange,
      managedByParent = false,
      onStateChange,
    },
    ref,
  ) {
  const showToast = useApiStore((state) => state.showToast)
  const [form, setForm] = useState<TracingFormState>(() => buildInitialForm(tracingStatus))
  const [savedSnapshot, setSavedSnapshot] = useState<string>(() => JSON.stringify(buildInitialForm(tracingStatus)))
  const [showSecret, setShowSecret] = useState(false)
  const [showOtlpHeaders, setShowOtlpHeaders] = useState(false)
  const [saving, setSaving] = useState(false)
  const [testingOtlp, setTestingOtlp] = useState(false)
  const [testingLangfuse, setTestingLangfuse] = useState(false)
  const [otlpTestResult, setOtlpTestResult] = useState<SinkTestResult | null>(null)
  const [langfuseTestResult, setLangfuseTestResult] = useState<SinkTestResult | null>(null)

  useEffect(() => {
    const next = buildInitialForm(tracingStatus)
    setForm(next)
    setSavedSnapshot(JSON.stringify(next))
  }, [tracingStatus])

  const isDirty = JSON.stringify(form) !== savedSnapshot

  useEffect(() => {
    onDirtyChange?.(isDirty)
  }, [isDirty, onDirtyChange])

  const sourceLabel =
    tracingStatus?.source === 'database'
      ? '数据库配置'
      : tracingStatus?.source === 'environment'
      ? '环境变量'
      : '未配置'

  const otlpHeadersConfigured = Boolean(
    (tracingStatus?.config?.otlp_headers_configured ?? tracingStatus?.otlp?.headers_configured) &&
      !form.clear_otlp_headers,
  )
  const langfuseSecretConfigured = Boolean(
    (tracingStatus?.config?.has_langfuse_secret_key ?? tracingStatus?.langfuse?.credentials_configured) &&
      !form.clear_langfuse_secret,
  )

  const handleSave = useCallback(async (): Promise<boolean> => {
    setSaving(true)
    setOtlpTestResult(null)
    setLangfuseTestResult(null)
    try {
      const res = await fetch('/api/agent/tracing/config', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          enabled: form.enabled,
          otlp_enabled: form.otlp_enabled,
          otlp_endpoint: form.otlp_endpoint.trim(),
          otlp_service_name: form.otlp_service_name.trim() || 'nova-studio',
          otlp_headers: form.otlp_headers.trim() || null,
          clear_otlp_headers: form.clear_otlp_headers,
          langfuse_enabled: form.langfuse_enabled,
          langfuse_host: form.langfuse_host.trim(),
          langfuse_public_key: form.langfuse_public_key.trim(),
          langfuse_secret_key: form.langfuse_secret_key.trim() || null,
          clear_langfuse_secret: form.clear_langfuse_secret,
        }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '保存链路导出配置失败'))
      }
      const next = (await res.json()) as TracingStatusResponse
      onStatusUpdated(next)
      showToast({ type: 'success', message: '可观测链路导出配置已保存并立即生效' }, 3000)
      return true
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '保存失败' }, 4000)
      return false
    } finally {
      setSaving(false)
    }
  }, [form, onStatusUpdated, showToast])

  const handleReset = useCallback(() => {
    const next = buildInitialForm(tracingStatus)
    setForm(next)
    setOtlpTestResult(null)
    setLangfuseTestResult(null)
  }, [tracingStatus])

  useImperativeHandle(ref, () => ({ save: handleSave, reset: handleReset }), [handleSave, handleReset])

  useEffect(() => {
    onStateChange?.({ dirty: isDirty, saving })
  }, [isDirty, saving, onStateChange])

  const handleTestTarget = async (target: 'otlp' | 'langfuse') => {
    const label = target === 'otlp' ? 'OTLP' : 'Langfuse'
    if (target === 'otlp') {
      setTestingOtlp(true)
      setOtlpTestResult(null)
    } else {
      setTestingLangfuse(true)
      setLangfuseTestResult(null)
    }
    try {
      const res = await fetch('/api/agent/tracing/test', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          target,
          otlp_enabled: target === 'otlp',
          otlp_endpoint: form.otlp_endpoint.trim(),
          otlp_service_name: form.otlp_service_name.trim() || 'nova-studio',
          otlp_headers: form.otlp_headers.trim() || null,
          clear_otlp_headers: form.clear_otlp_headers,
          langfuse_enabled: target === 'langfuse',
          langfuse_host: form.langfuse_host.trim(),
          langfuse_public_key: form.langfuse_public_key.trim(),
          langfuse_secret_key: form.langfuse_secret_key.trim() || null,
          clear_langfuse_secret: form.clear_langfuse_secret,
        }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, `测试 ${label} 连接失败`))
      }
      const raw = await res.json()
      const sinkResult: SinkTestResult = {
        ok: Boolean(raw.ok),
        latency_ms: Number(raw.latency_ms) || 0,
        error: raw.error || null,
      }
      if (target === 'otlp') {
        setOtlpTestResult(sinkResult)
      } else {
        setLangfuseTestResult(sinkResult)
      }
      if (sinkResult.ok) {
        showToast({ type: 'success', message: `${label} 探测 Trace 投递成功（${sinkResult.latency_ms}ms）` }, 3000)
      } else {
        showToast({ type: 'error', message: sinkResult.error || `${label} 连接测试未通过` }, 4500)
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : '测试异常'
      if (target === 'otlp') {
        setOtlpTestResult({ ok: false, latency_ms: 0, error: msg })
      } else {
        setLangfuseTestResult({ ok: false, latency_ms: 0, error: msg })
      }
      showToast({ type: 'error', message: msg }, 4000)
    } finally {
      if (target === 'otlp') {
        setTestingOtlp(false)
      } else {
        setTestingLangfuse(false)
      }
    }
  }

  const canTestOtlp = Boolean(form.otlp_endpoint.trim())
  const canTestLangfuse = Boolean(
    form.langfuse_host.trim() &&
      form.langfuse_public_key.trim() &&
      (form.langfuse_secret_key.trim() || langfuseSecretConfigured),
  )

  const inputCls =
    'w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-1.5 text-xs text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/40'

  return (
    <section className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-5 shadow-2xs space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <Activity className="h-4 w-4 text-blue-600 dark:text-blue-400" />
            <h4 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
              链路追踪导出
            </h4>
            <Badge
              variant="outline"
              className={
                tracingStatus?.enabled
                  ? 'border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300'
                  : 'border-slate-200 bg-slate-50 text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300'
              }
            >
              {tracingStatus?.enabled ? '导出已启用' : '未启用'}
            </Badge>
            <Badge variant="outline" className="text-[10px] border-slate-200 text-slate-500 dark:border-slate-700 dark:text-slate-400">
              来源：{sourceLabel}
            </Badge>
          </div>
          <p className="text-xs text-slate-500 dark:text-slate-400">
            异步将智能体每次运行的耗时、工具调用与 Token 指标导出到 Langfuse / OTLP（密钥自动脱敏且保存于服务端数据库配置，免重启生效）。
          </p>
        </div>
        <label className="flex items-center gap-2 text-xs font-medium text-slate-700 dark:text-slate-200 cursor-pointer shrink-0">
          <span>启用导出</span>
          <Switch
            size="sm"
            checked={form.enabled}
            onCheckedChange={(checked) => setForm((prev) => ({ ...prev, enabled: checked }))}
          />
        </label>
      </div>

      {tracingStatus && (
        <div className="text-[11px] font-mono text-slate-500 flex flex-wrap gap-x-4 gap-y-1">
          <span>队列深度：{tracingStatus.queue_depth}</span>
          <span>已入队：{tracingStatus.stats?.enqueued ?? 0}</span>
          <span>已导出：{tracingStatus.stats?.exported ?? 0}</span>
          <span>失败：{tracingStatus.stats?.failed ?? 0}</span>
          <span>丢弃：{tracingStatus.stats?.dropped ?? 0}</span>
        </div>
      )}

      <div className={`grid grid-cols-1 md:grid-cols-2 gap-4 transition-opacity ${form.enabled ? '' : 'opacity-70'}`}>
        {/* OTLP */}
        <div className="rounded-lg border border-slate-200/80 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-950/40 p-3.5 space-y-3 text-xs flex flex-col">
          <div className="flex items-center justify-between gap-2">
            <span className="font-semibold text-slate-800 dark:text-slate-100">OTLP / OpenTelemetry</span>
            <Switch
              size="sm"
              checked={form.otlp_enabled}
              onCheckedChange={(checked) => setForm((prev) => ({ ...prev, otlp_enabled: checked }))}
            />
          </div>
          <label className="block space-y-1">
            <span className="text-[11px] text-slate-600 dark:text-slate-300">端点地址（Endpoint）</span>
            <input
              type="url"
              placeholder="http://localhost:4318/v1/traces"
              value={form.otlp_endpoint}
              onChange={(e) => {
                setOtlpTestResult(null)
                setForm((prev) => ({ ...prev, otlp_endpoint: e.target.value }))
              }}
              className={`${inputCls} font-mono`}
            />
          </label>
          <label className="block space-y-1">
            <span className="text-[11px] text-slate-600 dark:text-slate-300">服务名（service.name）</span>
            <input
              type="text"
              placeholder="nova-studio"
              value={form.otlp_service_name}
              onChange={(e) => {
                setOtlpTestResult(null)
                setForm((prev) => ({ ...prev, otlp_service_name: e.target.value }))
              }}
              className={`${inputCls} font-mono`}
            />
          </label>
          <div className="space-y-1">
            <div className="flex items-center justify-between">
              <span className="text-[11px] text-slate-600 dark:text-slate-300">
                自定义 Headers（可选，格式 k=v,k2=v2）
              </span>
              {otlpHeadersConfigured && (
                <button
                  type="button"
                  onClick={() => {
                    setOtlpTestResult(null)
                    setForm((prev) => ({ ...prev, otlp_headers: '', clear_otlp_headers: true }))
                  }}
                  className="text-[10px] text-rose-500 hover:underline flex items-center gap-0.5 cursor-pointer"
                >
                  <Trash2 className="h-2.5 w-2.5" />
                  <span>清空</span>
                </button>
              )}
            </div>
            <div className="relative">
              <input
                type={showOtlpHeaders ? 'text' : 'password'}
                autoComplete="off"
                placeholder={
                  otlpHeadersConfigured
                    ? '已配置（留空保持不变）'
                    : 'Authorization=Bearer xxx'
                }
                value={form.otlp_headers}
                onChange={(e) => {
                  setOtlpTestResult(null)
                  setForm((prev) => ({ ...prev, otlp_headers: e.target.value, clear_otlp_headers: false }))
                }}
                className={`${inputCls} font-mono pr-8`}
              />
              <button
                type="button"
                onClick={() => setShowOtlpHeaders((v) => !v)}
                aria-label={showOtlpHeaders ? '隐藏 OTLP Headers' : '显示 OTLP Headers'}
                className="absolute right-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer"
              >
                {showOtlpHeaders ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
              </button>
            </div>
          </div>
          <div className="mt-auto pt-1 flex flex-wrap items-center justify-between gap-2">
            <div className="min-w-0 flex-1">
              {otlpTestResult && (
                <span
                  className={`inline-flex items-center gap-1 text-[11px] ${
                    otlpTestResult.ok
                      ? 'text-emerald-700 dark:text-emerald-300'
                      : 'text-rose-600 dark:text-rose-400'
                  }`}
                >
                  {otlpTestResult.ok ? (
                    <>
                      <CheckCircle2 className="h-3 w-3 shrink-0" />
                      <span>投递成功（{otlpTestResult.latency_ms}ms）</span>
                    </>
                  ) : (
                    <span className="break-all">
                      失败（{otlpTestResult.latency_ms}ms）：{otlpTestResult.error || '请检查地址与 Headers'}
                    </span>
                  )}
                </span>
              )}
            </div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => void handleTestTarget('otlp')}
              disabled={testingOtlp || saving || !canTestOtlp}
              className="h-7 px-2.5 text-[11px] cursor-pointer shrink-0"
            >
              {testingOtlp ? (
                <Loader2 className="h-3 w-3 mr-1 animate-spin" />
              ) : (
                <Zap className="h-3 w-3 mr-1" />
              )}
              测试 OTLP
            </Button>
          </div>
        </div>

        {/* Langfuse */}
        <div className="rounded-lg border border-slate-200/80 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-950/40 p-3.5 space-y-3 text-xs flex flex-col">
          <div className="flex items-center justify-between gap-2">
            <span className="font-semibold text-slate-800 dark:text-slate-100">Langfuse</span>
            <Switch
              size="sm"
              checked={form.langfuse_enabled}
              onCheckedChange={(checked) => setForm((prev) => ({ ...prev, langfuse_enabled: checked }))}
            />
          </div>
          <label className="block space-y-1">
            <span className="text-[11px] text-slate-600 dark:text-slate-300">Host 地址</span>
            <input
              type="url"
              placeholder="https://cloud.langfuse.com"
              value={form.langfuse_host}
              onChange={(e) => {
                setLangfuseTestResult(null)
                setForm((prev) => ({ ...prev, langfuse_host: e.target.value }))
              }}
              className={`${inputCls} font-mono`}
            />
          </label>
          <label className="block space-y-1">
            <span className="text-[11px] text-slate-600 dark:text-slate-300">Public Key</span>
            <input
              type="text"
              placeholder="pk-lf-..."
              value={form.langfuse_public_key}
              onChange={(e) => {
                setLangfuseTestResult(null)
                setForm((prev) => ({ ...prev, langfuse_public_key: e.target.value }))
              }}
              className={`${inputCls} font-mono`}
            />
          </label>
          <div className="space-y-1">
            <div className="flex items-center justify-between">
              <span className="text-[11px] text-slate-600 dark:text-slate-300">Secret Key</span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setShowSecret((prev) => !prev)}
                  className="text-[10px] text-slate-500 hover:text-slate-700 dark:hover:text-slate-300 flex items-center gap-0.5 cursor-pointer"
                >
                  {showSecret ? <EyeOff className="h-2.5 w-2.5" /> : <Eye className="h-2.5 w-2.5" />}
                  <span>{showSecret ? '隐藏' : '显示'}</span>
                </button>
                {langfuseSecretConfigured && (
                  <button
                    type="button"
                    onClick={() => {
                      setLangfuseTestResult(null)
                      setForm((prev) => ({ ...prev, langfuse_secret_key: '', clear_langfuse_secret: true }))
                    }}
                    className="text-[10px] text-rose-500 hover:underline flex items-center gap-0.5 cursor-pointer"
                  >
                    <Trash2 className="h-2.5 w-2.5" />
                    <span>清空</span>
                  </button>
                )}
              </div>
            </div>
            <input
              type={showSecret ? 'text' : 'password'}
              autoComplete="off"
              placeholder={
                langfuseSecretConfigured
                  ? tracingStatus?.config?.langfuse_secret_key_masked || '已配置（留空保持不变）'
                  : 'sk-lf-...'
              }
              value={form.langfuse_secret_key}
              onChange={(e) => {
                setLangfuseTestResult(null)
                setForm((prev) => ({ ...prev, langfuse_secret_key: e.target.value, clear_langfuse_secret: false }))
              }}
              className={`${inputCls} font-mono`}
            />
          </div>
          <div className="mt-auto pt-1 flex flex-wrap items-center justify-between gap-2">
            <div className="min-w-0 flex-1">
              {langfuseTestResult && (
                <span
                  className={`inline-flex items-center gap-1 text-[11px] ${
                    langfuseTestResult.ok
                      ? 'text-emerald-700 dark:text-emerald-300'
                      : 'text-rose-600 dark:text-rose-400'
                  }`}
                >
                  {langfuseTestResult.ok ? (
                    <>
                      <CheckCircle2 className="h-3 w-3 shrink-0" />
                      <span>投递成功（{langfuseTestResult.latency_ms}ms）</span>
                    </>
                  ) : (
                    <span className="break-all">
                      失败（{langfuseTestResult.latency_ms}ms）：{langfuseTestResult.error || '请检查地址与密钥'}
                    </span>
                  )}
                </span>
              )}
            </div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => void handleTestTarget('langfuse')}
              disabled={testingLangfuse || saving || !canTestLangfuse}
              className="h-7 px-2.5 text-[11px] cursor-pointer shrink-0"
            >
              {testingLangfuse ? (
                <Loader2 className="h-3 w-3 mr-1 animate-spin" />
              ) : (
                <Zap className="h-3 w-3 mr-1" />
              )}
              测试 Langfuse
            </Button>
          </div>
        </div>
      </div>

      {!managedByParent && (
        <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
          <span className={`text-[11px] ${isDirty ? 'text-amber-700 dark:text-amber-400' : 'text-slate-400'}`}>
            {isDirty ? '链路追踪配置有未保存更改' : '链路追踪配置已与服务端同步'}
          </span>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              size="sm"
              onClick={() => void handleSave()}
              disabled={saving || !isDirty}
              className="h-8 text-xs cursor-pointer bg-blue-600 hover:bg-blue-500 text-white"
            >
              {saving ? <Loader2 className="h-3.5 w-3.5 mr-1.5 animate-spin" /> : <Save className="h-3.5 w-3.5 mr-1.5" />}
              保存链路配置
            </Button>
          </div>
        </div>
      )}
    </section>
  )
})
