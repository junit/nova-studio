import { forwardRef, useCallback, useEffect, useImperativeHandle, useState } from 'react'
import { CheckCircle2, Loader2, Search, TestTube2, Trash2, XCircle } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { authHeaders } from '@/lib/auth'
import { extractApiError } from '@/lib/http'
import { useApiStore } from '@/stores/apiStore'

type SearchProviderId = 'tavily' | 'bocha' | 'brave' | 'searxng'

interface SearchProviderMeta {
  id: SearchProviderId
  name: string
  default_base_url: string
  requires_api_key: boolean
  hint: string
}

interface SearchConfigView {
  provider: SearchProviderId
  base_url: string
  effective_base_url?: string
  api_key_masked?: string
  has_api_key?: boolean
  max_results: number
  timeout_seconds: number
}

export interface WebSearchSettingsCardHandle {
  save: () => Promise<boolean>
}

interface WebSearchSettingsCardProps {
  enabled: boolean
  onToggleEnabled: (checked: boolean) => void
  disabled?: boolean
  onDirtyChange?: (dirty: boolean) => void
  onSaveAll?: () => Promise<void>
}

const inputClass =
  'h-9 w-full rounded-xl border border-slate-200 bg-white px-3 text-xs text-slate-900 transition-colors placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/20 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:placeholder:text-slate-500'

const DEFAULT_PROVIDERS: SearchProviderMeta[] = [
  { id: 'tavily', name: 'Tavily Search', default_base_url: 'https://api.tavily.com/search', requires_api_key: true, hint: '专为 AI Agent 优化的检索接口' },
  { id: 'bocha', name: '博查 (Bocha)', default_base_url: 'https://api.bochaai.com/v1/web-search', requires_api_key: true, hint: '中文网页与国内资讯检索表现优异' },
  { id: 'brave', name: 'Brave Search', default_base_url: 'https://api.search.brave.com/res/v1/web/search', requires_api_key: true, hint: '独立索引搜索引擎，隐私友好' },
  { id: 'searxng', name: 'SearXNG（自托管）', default_base_url: '', requires_api_key: false, hint: '连接自建 SearXNG 实例（需开启 JSON 输出）' },
]

export const WebSearchSettingsCard = forwardRef<WebSearchSettingsCardHandle, WebSearchSettingsCardProps>(
  function WebSearchSettingsCard(
    {
      enabled,
      onToggleEnabled,
      disabled = false,
      onDirtyChange,
      onSaveAll,
    },
    ref,
  ) {
  const showToast = useApiStore((state) => state.showToast)
  const [providers, setProviders] = useState<SearchProviderMeta[]>(DEFAULT_PROVIDERS)
  const [config, setConfig] = useState<SearchConfigView>({
    provider: 'tavily',
    base_url: '',
    max_results: 5,
    timeout_seconds: 12,
  })
  const [savedConfig, setSavedConfig] = useState<SearchConfigView>({
    provider: 'tavily',
    base_url: '',
    max_results: 5,
    timeout_seconds: 12,
  })
  const [apiKeyInput, setApiKeyInput] = useState('')
  const [clearApiKey, setClearApiKey] = useState(false)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<{
    success: boolean
    latency_ms: number
    count: number
    sample_titles?: string[]
    error?: string | null
  } | null>(null)

  const loadConfig = useCallback(async () => {
    setLoading(true)
    try {
      const res = await fetch('/api/agent/web-search/config', {
        headers: authHeaders(),
        cache: 'no-store',
      })
      if (!res.ok) return
      const data = await res.json()
      if (Array.isArray(data?.providers) && data.providers.length > 0) {
        setProviders(data.providers)
      }
      if (data?.config) {
        setConfig(data.config)
        setSavedConfig(data.config)
      }
    } catch {
      // Ignore silent load errors when backend endpoint is not mounted
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadConfig()
  }, [loadConfig])

  const isDirty =
    config.provider !== savedConfig.provider ||
    config.base_url.trim() !== savedConfig.base_url.trim() ||
    (Number(config.max_results) || 5) !== (Number(savedConfig.max_results) || 5) ||
    (Number(config.timeout_seconds) || 12) !== (Number(savedConfig.timeout_seconds) || 12) ||
    Boolean(apiKeyInput.trim()) ||
    clearApiKey

  useEffect(() => {
    onDirtyChange?.(isDirty)
  }, [isDirty, onDirtyChange])

  const activeProvider = providers.find((item) => item.id === config.provider) || providers[0]

  const handleSave = useCallback(async (): Promise<boolean> => {
    setSaving(true)
    try {
      const res = await fetch('/api/agent/web-search/config', {
        method: 'PUT',
        headers: authHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({
          provider: config.provider,
          base_url: config.base_url.trim(),
          api_key: apiKeyInput.trim() || undefined,
          clear_api_key: clearApiKey,
          max_results: Number(config.max_results) || 5,
          timeout_seconds: Number(config.timeout_seconds) || 12,
        }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '保存联网搜索配置失败'))
      }
      const data = await res.json()
      if (data?.config) {
        setConfig(data.config)
        setSavedConfig(data.config)
      }
      setApiKeyInput('')
      setClearApiKey(false)
      showToast({ type: 'success', message: '联网搜索配置已保存' })
      return true
    } catch (error) {
      showToast({
        type: 'error',
        message: error instanceof Error ? error.message : '保存联网搜索配置失败',
      })
      return false
    } finally {
      setSaving(false)
    }
  }, [config, apiKeyInput, clearApiKey, showToast])

  useImperativeHandle(ref, () => ({ save: handleSave }), [handleSave])

  const handleTest = async () => {
    setTesting(true)
    setTestResult(null)
    try {
      const res = await fetch('/api/agent/web-search/test', {
        method: 'POST',
        headers: authHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({
          query: 'Nova Studio',
          provider: config.provider,
          base_url: config.base_url.trim(),
          api_key: clearApiKey ? '' : apiKeyInput.trim() || undefined,
          max_results: 3,
          timeout_seconds: Number(config.timeout_seconds) || 12,
        }),
      })
      const data = await res.json()
      setTestResult(data)
    } catch (error) {
      setTestResult({
        success: false,
        latency_ms: 0,
        count: 0,
        error: error instanceof Error ? error.message : '测试请求失败',
      })
    } finally {
      setTesting(false)
    }
  }

  return (
    <div className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900 space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-slate-100 pb-3 dark:border-slate-800">
        <div className="flex items-start gap-2.5">
          <Search className="mt-0.5 h-4 w-4 shrink-0 text-sky-600 dark:text-sky-400" />
          <div>
            <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">
              联网搜索策略（Web Search）
            </h4>
            <p className="mt-0.5 text-[11px] leading-5 text-slate-500 dark:text-slate-400">
              支持 Tavily / 博查 / Brave / 自托管 SearXNG，为智能体补齐「先搜索找入口 → 再精读 / 浏览器交互」链路。搜索结果默认视为不可信数据并触发写操作污点审批。
            </p>
          </div>
        </div>
        <div className="inline-flex items-center gap-2 text-[11px] text-slate-600 dark:text-slate-300">
          <span>启用</span>
          <Switch
            id="web-search-cap-enabled"
            aria-label="启用联网搜索"
            checked={enabled}
            disabled={disabled}
            onCheckedChange={onToggleEnabled}
          />
        </div>
      </div>

      <fieldset disabled={disabled || loading} className="space-y-4">
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <div className="space-y-1.5">
            <label htmlFor="web-search-provider" className="block text-xs font-medium text-slate-700 dark:text-slate-300">
              搜索引擎
            </label>
            <select
              id="web-search-provider"
              value={config.provider}
              onChange={(e) => {
                setConfig((prev) => ({ ...prev, provider: e.target.value as SearchProviderId }))
                setTestResult(null)
              }}
              className={inputClass}
            >
              {providers.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name}
                </option>
              ))}
            </select>
            {activeProvider?.hint && (
              <p className="text-[11px] text-slate-400">{activeProvider.hint}</p>
            )}
          </div>

          <div className="space-y-1.5">
            <label htmlFor="web-search-base-url" className="block text-xs font-medium text-slate-700 dark:text-slate-300">
              接口地址（Base URL，可选覆盖）
            </label>
            <input
              id="web-search-base-url"
              type="text"
              value={config.base_url}
              onChange={(e) => setConfig((prev) => ({ ...prev, base_url: e.target.value }))}
              placeholder={activeProvider?.default_base_url || 'https://search.example.com'}
              className={`${inputClass} font-mono`}
            />
          </div>
        </div>

        <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
          <div className="space-y-1.5 md:col-span-2">
            <div className="flex items-center justify-between gap-2">
              <label htmlFor="web-search-api-key" className="text-xs font-medium text-slate-700 dark:text-slate-300">
                API Key {activeProvider?.requires_api_key ? '（必填）' : '（可选）'}
              </label>
              {config.has_api_key && !clearApiKey && (
                <div className="flex items-center gap-1.5">
                  <span className="rounded bg-emerald-50 px-1.5 py-0.5 font-mono text-[10px] text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300">
                    已配置 {config.api_key_masked}
                  </span>
                  <button
                    type="button"
                    onClick={() => setClearApiKey(true)}
                    className="inline-flex items-center gap-0.5 text-[10px] text-rose-600 hover:underline cursor-pointer"
                  >
                    <Trash2 className="h-2.5 w-2.5" />
                    <span>清除</span>
                  </button>
                </div>
              )}
              {clearApiKey && (
                <button
                  type="button"
                  onClick={() => setClearApiKey(false)}
                  className="text-[10px] text-slate-500 hover:underline cursor-pointer"
                >
                  撤销清除
                </button>
              )}
            </div>
            <input
              id="web-search-api-key"
              type="password"
              value={apiKeyInput}
              disabled={clearApiKey}
              onChange={(e) => setApiKeyInput(e.target.value)}
              placeholder={config.has_api_key && !clearApiKey ? '留空保持当前密钥不变' : '输入搜索引擎 API Key'}
              className={`${inputClass} font-mono`}
            />
          </div>

          <div className="grid grid-cols-2 gap-2">
            <div className="space-y-1.5">
              <label htmlFor="web-search-max-results" className="block text-xs font-medium text-slate-700 dark:text-slate-300">
                默认条数
              </label>
              <input
                id="web-search-max-results"
                type="number"
                min={1}
                max={10}
                value={config.max_results}
                onChange={(e) => setConfig((prev) => ({ ...prev, max_results: Number(e.target.value) || 5 }))}
                className={`${inputClass} font-mono`}
              />
            </div>
            <div className="space-y-1.5">
              <label htmlFor="web-search-timeout" className="block text-xs font-medium text-slate-700 dark:text-slate-300">
                超时（秒）
              </label>
              <input
                id="web-search-timeout"
                type="number"
                min={3}
                max={30}
                value={config.timeout_seconds}
                onChange={(e) => setConfig((prev) => ({ ...prev, timeout_seconds: Number(e.target.value) || 12 }))}
                className={`${inputClass} font-mono`}
              />
            </div>
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
          <div className="text-[11px] text-slate-500">
            {testResult && (
              testResult.success ? (
                <span className="inline-flex items-center gap-1 text-emerald-700 dark:text-emerald-300">
                  <CheckCircle2 className="h-3.5 w-3.5" />
                  <span>连通成功（{testResult.latency_ms}ms，返回 {testResult.count} 条）</span>
                </span>
              ) : (
                <span className="inline-flex items-center gap-1 text-rose-600 dark:text-rose-400">
                  <XCircle className="h-3.5 w-3.5" />
                  <span>{testResult.error || '测试失败'}</span>
                </span>
              )
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {isDirty && (
              <span className="text-[11px] text-amber-700 dark:text-amber-400">
                有未保存更改
              </span>
            )}
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={testing || saving}
              onClick={() => void handleTest()}
              className="h-8 text-xs gap-1.5 cursor-pointer"
            >
              {testing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <TestTube2 className="h-3.5 w-3.5" />}
              <span>测试搜索</span>
            </Button>
            {isDirty && (
              <Button
                type="button"
                size="sm"
                disabled={saving || disabled}
                onClick={() => void (onSaveAll ? onSaveAll() : handleSave())}
                className="h-8 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
              >
                {saving ? '保存中…' : '保存搜索配置'}
              </Button>
            )}
          </div>
        </div>
      </fieldset>
    </div>
  )
})
