import { useEffect, useMemo, useState } from 'react'
import {
  Activity,
  ArrowLeft,
  Check,
  CheckCircle2,
  Cloud,
  Cpu,
  Eye,
  EyeOff,
  KeyRound,
  Loader2,
  RefreshCw,
  Search,
  Server,
  ShieldAlert,
  SlidersHorizontal,
  Sparkles,
  Wrench,
  XCircle,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import {
  usePlatformGovernanceForm,
  type ProviderOption,
} from '@/hooks/usePlatformGovernanceForm'
import { modelLimits } from '@/lib/agent-settings'
import { DEFAULT_BASE_URL } from '@/lib/defaults'
import { CapabilitySettings } from './CapabilitySettings'
import { ModelCombobox } from './ModelCombobox'
import { PlatformSecuritySettings } from './PlatformSecuritySettings'

export type PlatformGovernanceSection = 'model' | 'network' | 'security'

const MODEL_INPUT_CLASS =
  'h-9 w-full rounded-xl border border-slate-200 bg-white px-3 text-xs text-slate-900 transition-colors placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/20 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:placeholder:text-slate-500'

function providerMeta(provider: ProviderOption): {
  label: string
  badgeClass: string
  subtitle: string
  Icon: typeof Cloud
} {
  const id = provider.id.toLowerCase()
  if (id === 'ollama') {
    return {
      label: '本地',
      badgeClass: 'bg-emerald-50 text-emerald-700 border-emerald-200/80 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-900/60',
      subtitle: 'localhost:11434 · 免密钥',
      Icon: Server,
    }
  }
  if (id === 'custom') {
    return {
      label: '自定义',
      badgeClass: 'bg-slate-100 text-slate-600 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700',
      subtitle: '任意 OpenAI 兼容网关 / 本地服务',
      Icon: Wrench,
    }
  }
  let host = provider.default_base_url
  try {
    host = provider.default_base_url ? new URL(provider.default_base_url).host : '云端 API'
  } catch {
    host = provider.default_base_url || '云端 API'
  }
  return {
    label: '云端',
    badgeClass: 'bg-blue-50 text-blue-700 border-blue-200/80 dark:bg-blue-950/40 dark:text-blue-300 dark:border-blue-900/60',
    subtitle: host,
    Icon: Cloud,
  }
}

function isLoopbackBaseUrl(rawUrl: string): boolean {
  const value = rawUrl.trim()
  if (!value) return false
  try {
    const parsed = new URL(value)
    const host = parsed.hostname.toLowerCase()
    return host === 'localhost' || host === '127.0.0.1' || host === '::1' || host === '[::1]'
  } catch {
    return /(?:localhost|127\.0\.0\.1|\[?::1\]?)/i.test(value)
  }
}

function mentionsLocalPortPolicy(text: string): boolean {
  return /允许列表|本地模型端口|LOCAL_MODEL_ALLOWED_PORTS/.test(text)
}

export function PlatformGovernancePanel({
  section,
  onNavigateSection,
}: {
  section: PlatformGovernanceSection
  onNavigateSection?: (next: PlatformGovernanceSection) => void
}) {
  const [confirmReload, setConfirmReload] = useState(false)
  const [showApiKey, setShowApiKey] = useState(false)
  const [providerQuery, setProviderQuery] = useState('')
  const {
    requests,
    savedModel,
    model,
    setModel,
    fallbackModelsText,
    setFallbackModelsText,
    providerOptions,
    apiKey,
    setApiKey,
    catalog,
    draft,
    setDraft,
    loading,
    forbidden,
    saving,
    activating,
    error,
    errorField,
    conflict,
    notice,
    availableModels,
    fetchingModels,
    modelNotice,
    testing,
    testResult,
    setTestResult,
    isViewingActiveProvider,
    viewedProviderDirty,
    dirtyProviderIds,
    policyDirty,
    deploymentDirty,
    dirty,
    changed,
    changeModel,
    selectProvider,
    performReload,
    save,
    activateViewedProvider,
    fetchModels,
    testConnection,
  } = usePlatformGovernanceForm({
    onValidationError: (page) => {
      const nextSection: PlatformGovernanceSection =
        page === 'web' ? 'network' : page === 'capabilities' ? 'security' : 'model'
      onNavigateSection?.(nextSection)
    },
    onSaveError: (page) => {
      const nextSection: PlatformGovernanceSection =
        page === 'web' ? 'network' : page === 'capabilities' ? 'security' : 'model'
      onNavigateSection?.(nextSection)
    },
  })

  useEffect(() => {
    const abort = requests.current
    return () => {
      abort.forEach((c) => c.abort())
    }
  }, [requests])

  const selectedProvider = useMemo(
    () => providerOptions.find((item) => item.id === model?.provider) || providerOptions[0],
    [providerOptions, model?.provider],
  )

  const activeDefaultProvider = useMemo(
    () => providerOptions.find((item) => item.id === savedModel?.provider),
    [providerOptions, savedModel?.provider],
  )

  const filteredProviders = useMemo(() => {
    const q = providerQuery.trim().toLowerCase()
    if (!q) return providerOptions
    return providerOptions.filter(
      (item) =>
        item.name.toLowerCase().includes(q) ||
        item.id.toLowerCase().includes(q) ||
        item.default_base_url.toLowerCase().includes(q),
    )
  }, [providerOptions, providerQuery])

  const configuredProviderIds = useMemo(() => {
    const ids = new Set<string>()
    if (!savedModel) return ids
    const profiles = savedModel.provider_profiles || {}
    for (const item of providerOptions) {
      const profile = profiles[item.id]
      if (!profile) continue
      if (profile.has_api_key) {
        ids.add(item.id)
      } else if ((item.id === 'ollama' || item.id === 'custom') && profile.base_url.trim()) {
        ids.add(item.id)
      }
    }
    if (savedModel.provider) ids.add(savedModel.provider)
    return ids
  }, [savedModel, providerOptions])

  const comboboxModels = useMemo(() => {
    const merged = [...availableModels, ...(selectedProvider?.models || [])]
    return [...new Set(merged.filter((item) => typeof item === 'string' && item.trim()))]
  }, [availableModels, selectedProvider])

  const quickPickModels = useMemo(() => {
    const source = availableModels.length > 0 ? availableModels : selectedProvider?.models || []
    return [...new Set(source.filter((item) => typeof item === 'string' && item.trim()))].slice(0, 12)
  }, [availableModels, selectedProvider])

  if (loading) {
    return (
      <div className="w-full p-6 flex items-center gap-2 text-sm text-slate-500 dark:text-slate-400" role="status">
        <Loader2 className="h-4 w-4 animate-spin" />
        <span>正在加载全局平台配置…</span>
      </div>
    )
  }

  if (forbidden) {
    return (
      <div className="mx-auto max-w-2xl p-8 text-center space-y-3">
        <ShieldAlert className="mx-auto h-8 w-8 text-amber-500" />
        <h3 className="text-base font-semibold text-slate-900 dark:text-slate-100">仅管理员可管理全局平台策略</h3>
        <p className="text-sm text-slate-500 dark:text-slate-400">
          模型配置、网络代理例外、以及全平台风控策略仅对管理员开放。如需调整联系系统管理员处理。
        </p>
      </div>
    )
  }

  if (!model || !catalog || !draft) {
    return (
      <div className="w-full p-6 space-y-3">
        <p role="alert" className="text-sm text-rose-600 dark:text-rose-400">
          {error || '未能载入全局配置'}
        </p>
        <Button type="button" variant="outline" size="sm" onClick={performReload}>
          <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
          重新载入
        </Button>
      </div>
    )
  }

  const isLocalUrl = isLoopbackBaseUrl(model.base_url)
  const viewedSavedProfile = savedModel?.provider_profiles?.[model.provider]
  const hasSavedKeyForProvider = Boolean(
    viewedSavedProfile ? viewedSavedProfile.has_api_key : savedModel?.has_api_key && model.provider === savedModel.provider,
  )
  const savedKeyMasked = viewedSavedProfile?.api_key_masked || (model.provider === savedModel?.provider ? savedModel.api_key_masked : '')
  const activeMeta = selectedProvider ? providerMeta(selectedProvider) : null
  const ActiveIcon = activeMeta?.Icon || Cpu
  const limitMap = Object.fromEntries(modelLimits.map((entry) => [entry[0], entry])) as Record<
    (typeof modelLimits)[number][0],
    (typeof modelLimits)[number]
  >
  const canLiveTest = Boolean(model.base_url.trim() && model.model_name.trim())
  const modelBarDirty = section === 'model' ? viewedProviderDirty || policyDirty || deploymentDirty : dirty
  const saveButtonLabel =
    saving && !activating
      ? '保存中…'
      : section === 'model' && !isViewingActiveProvider && viewedProviderDirty
      ? `保存「${selectedProvider?.name || model.provider}」配置`
      : '保存更改'

  return (
    <div className="flex h-full min-h-0 flex-col">
      {section === 'model' ? (
        <section
          aria-label="全局模型配置"
          className="flex flex-1 min-h-0 flex-col overflow-hidden lg:flex-row"
        >
          {/* 左侧：厂商列表（参考 Cherry Studio / LobeChat：点击仅切换查看/编辑，不改动全局默认） */}
          <aside className="flex w-full shrink-0 flex-col border-b border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/70 lg:w-64 lg:border-b-0 lg:border-r xl:w-72">
            <div className="space-y-2.5 border-b border-slate-100 p-3 dark:border-slate-800/80">
              <div className="flex items-center justify-between px-1">
                <div className="flex items-center gap-2">
                  <Cpu className="h-4 w-4 text-slate-500 dark:text-slate-400" />
                  <span className="text-xs font-semibold text-slate-800 dark:text-slate-100">模型厂商</span>
                </div>
                <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[10px] font-medium text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                  已配 {configuredProviderIds.size}/{providerOptions.length}
                </span>
              </div>
              <div className="relative">
                <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
                <input
                  type="text"
                  value={providerQuery}
                  onChange={(event) => setProviderQuery(event.target.value)}
                  placeholder="搜索厂商..."
                  className="h-8 w-full rounded-lg border border-slate-200 bg-slate-50/70 pl-8 pr-2.5 text-xs text-slate-800 placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:bg-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/20 dark:border-slate-700/80 dark:bg-slate-950/60 dark:text-slate-100"
                />
              </div>
            </div>

            <div className="flex gap-2 overflow-x-auto p-3 lg:flex-1 lg:flex-col lg:overflow-x-visible lg:overflow-y-auto">
              {filteredProviders.map((item) => {
                const selected = model.provider === item.id
                const isDefault = savedModel?.provider === item.id
                const isConfigured = configuredProviderIds.has(item.id)
                const isItemDirty = dirtyProviderIds.has(item.id)
                const meta = providerMeta(item)
                const Icon = meta.Icon
                return (
                  <button
                    key={item.id}
                    type="button"
                    disabled={saving || testing}
                    onClick={() => {
                      if (item.id === model.provider) return
                      setShowApiKey(false)
                      selectProvider(item.id)
                    }}
                    className={`group flex min-w-[190px] shrink-0 cursor-pointer flex-col gap-1.5 rounded-xl border p-2.5 text-left transition-all disabled:cursor-not-allowed disabled:opacity-60 lg:min-w-0 ${
                      selected
                        ? 'border-blue-500 bg-blue-50/70 shadow-xs ring-1 ring-blue-500/20 dark:border-blue-500/80 dark:bg-blue-950/30'
                        : 'border-slate-200/90 bg-white hover:border-slate-300 hover:bg-slate-50/80 dark:border-slate-800 dark:bg-slate-900 dark:hover:border-slate-700 dark:hover:bg-slate-800/60'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex min-w-0 items-center gap-1.5">
                        <Icon
                          className={`h-3.5 w-3.5 shrink-0 ${
                            selected ? 'text-blue-600 dark:text-blue-400' : 'text-slate-400 dark:text-slate-500'
                          }`}
                        />
                        <span
                          className={`truncate text-xs font-semibold ${
                            selected ? 'text-blue-900 dark:text-blue-100' : 'text-slate-800 dark:text-slate-200'
                          }`}
                        >
                          {item.name}
                        </span>
                        {isItemDirty && (
                          <span
                            title="有未保存更改"
                            className="h-1.5 w-1.5 shrink-0 rounded-full bg-amber-500"
                          />
                        )}
                      </div>
                      <span className={`shrink-0 rounded-md border px-1.5 py-0.5 text-[10px] font-medium ${meta.badgeClass}`}>
                        {meta.label}
                      </span>
                    </div>
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate font-mono text-[10px] text-slate-500 dark:text-slate-400">
                        {meta.subtitle}
                      </span>
                      {isDefault ? (
                        <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-emerald-50 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300">
                          <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
                          默认
                        </span>
                      ) : isConfigured ? (
                        <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                          <span className="h-1.5 w-1.5 rounded-full bg-blue-500" />
                          已配
                        </span>
                      ) : (
                        <span className="shrink-0 text-[10px] text-slate-400 dark:text-slate-500">未配</span>
                      )}
                    </div>
                  </button>
                )
              })}
              {filteredProviders.length === 0 && (
                <p className="px-2 py-4 text-center text-xs text-slate-400">没有匹配的厂商</p>
              )}
            </div>

            <div className="hidden border-t border-slate-100 px-4 py-3 text-[11px] leading-5 text-slate-500 dark:border-slate-800/80 dark:text-slate-400 lg:block">
              点击左侧仅切换查看/编辑对应厂商档案，密钥互不覆盖；需切换全局生效厂商时请点击右上角「设为当前默认」。
            </div>
          </aside>

          {/* 右侧：全局默认横幅 + 厂商独立档案卡片 + 全局运行参数 */}
          <div className="flex-1 min-w-0 overflow-y-auto bg-slate-50/50 p-4 dark:bg-slate-950 sm:p-6">
            <div className="mx-auto max-w-4xl space-y-4">
              {/* 全局当前默认状态栏 */}
              {savedModel && (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-emerald-200/80 bg-emerald-50/50 px-3.5 py-2 text-xs dark:border-emerald-900/50 dark:bg-emerald-950/20">
                  <div className="flex min-w-0 flex-wrap items-center gap-2 text-emerald-900 dark:text-emerald-200">
                    <span className="inline-flex h-2 w-2 shrink-0 rounded-full bg-emerald-500" />
                    <span className="font-medium">当前全局默认：</span>
                    <span className="rounded-md bg-white/90 px-2 py-0.5 font-semibold text-slate-800 shadow-xs dark:bg-slate-900 dark:text-slate-100">
                      {activeDefaultProvider?.name || savedModel.provider}
                    </span>
                    <span className="rounded-md bg-white/80 px-2 py-0.5 font-mono text-[11px] text-slate-700 dark:bg-slate-900/80 dark:text-slate-200">
                      {savedModel.model_name || '未设置模型'}
                    </span>
                  </div>
                  {!isViewingActiveProvider && (
                    <button
                      type="button"
                      onClick={() => {
                        setShowApiKey(false)
                        selectProvider(savedModel.provider)
                      }}
                      className="inline-flex shrink-0 cursor-pointer items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium text-emerald-700 transition-colors hover:bg-emerald-100/70 dark:text-emerald-300 dark:hover:bg-emerald-900/40"
                    >
                      <ArrowLeft className="h-3 w-3" />
                      回到当前默认
                    </button>
                  )}
                </div>
              )}

              {/* Card 1: 当前查看的厂商概览 + 测试连接 + 设为默认 */}
              <div className="rounded-xl border border-slate-200/90 bg-white p-4 shadow-xs dark:border-slate-800 dark:bg-slate-900">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0 space-y-1.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-blue-50 text-blue-600 dark:bg-blue-950/50 dark:text-blue-400">
                        <ActiveIcon className="h-4 w-4" />
                      </span>
                      <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                        {selectedProvider?.name || model.provider}
                      </h3>
                      {activeMeta && (
                        <span className={`rounded-md border px-1.5 py-0.5 text-[10px] font-medium ${activeMeta.badgeClass}`}>
                          {activeMeta.label}
                        </span>
                      )}
                      {viewedProviderDirty && (
                        <span className="rounded-md bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:bg-amber-950/40 dark:text-amber-300">
                          未保存修改
                        </span>
                      )}
                    </div>
                    <div className="flex flex-wrap items-center gap-2 text-[11px] text-slate-500 dark:text-slate-400">
                      <span className="rounded-md bg-slate-100 px-2 py-0.5 font-mono text-slate-700 dark:bg-slate-800 dark:text-slate-200">
                        {model.model_name.trim() || '未选择模型'}
                      </span>
                      <span
                        className={`inline-flex items-center gap-1 rounded-md px-2 py-0.5 ${
                          hasSavedKeyForProvider || apiKey.trim()
                            ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300'
                            : model.provider === 'ollama' || isLocalUrl
                            ? 'bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300'
                            : 'bg-amber-50 text-amber-700 dark:bg-amber-950/40 dark:text-amber-300'
                        }`}
                      >
                        <KeyRound className="h-3 w-3" />
                        {apiKey.trim()
                          ? '待保存新密钥'
                          : hasSavedKeyForProvider
                          ? `已保存 ${savedKeyMasked || '密钥'}`
                          : model.provider === 'ollama' || isLocalUrl
                          ? '本地免密钥'
                          : '未配置密钥'}
                      </span>
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      className="h-8 rounded-lg px-3 text-xs"
                      onClick={() => void testConnection({ live: true })}
                      disabled={testing || saving || !canLiveTest}
                    >
                      {testing ? (
                        <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                      ) : (
                        <Activity className="mr-1.5 h-3.5 w-3.5" />
                      )}
                      {testing ? '测试中…' : '测试连接'}
                    </Button>

                    {isViewingActiveProvider ? (
                      <span className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-emerald-200 bg-emerald-50 px-3 text-xs font-medium text-emerald-700 dark:border-emerald-900/60 dark:bg-emerald-950/40 dark:text-emerald-300">
                        <Check className="h-3.5 w-3.5" />
                        当前全局默认
                      </span>
                    ) : (
                      <Button
                        type="button"
                        size="sm"
                        className="h-8 rounded-lg px-3 text-xs"
                        disabled={saving || testing || conflict || !model.model_name.trim()}
                        onClick={() => void activateViewedProvider()}
                      >
                        {activating ? (
                          <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <CheckCircle2 className="mr-1.5 h-3.5 w-3.5" />
                        )}
                        {activating ? '切换中…' : '设为当前默认'}
                      </Button>
                    )}
                  </div>
                </div>

                {testResult && (
                  <div
                    role={testResult.ok ? 'status' : 'alert'}
                    className={`mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs ${
                      testResult.ok
                        ? 'border-emerald-200 bg-emerald-50/70 text-emerald-800 dark:border-emerald-900/60 dark:bg-emerald-950/30 dark:text-emerald-300'
                        : 'border-rose-200 bg-rose-50/70 text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-300'
                    }`}
                  >
                    <span className="flex min-w-0 flex-1 items-center gap-1.5">
                      {testResult.ok ? (
                        <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
                      ) : (
                        <XCircle className="h-3.5 w-3.5 shrink-0" />
                      )}
                      <span className="break-all">{testResult.message}</span>
                    </span>
                    {!testResult.ok && mentionsLocalPortPolicy(testResult.message) && onNavigateSection && (
                      <button
                        type="button"
                        onClick={() => onNavigateSection('network')}
                        className="shrink-0 cursor-pointer font-medium underline underline-offset-2 hover:opacity-80"
                      >
                        前往网络代理配置端口 →
                      </button>
                    )}
                  </div>
                )}
              </div>

              <fieldset disabled={saving || testing} className="space-y-4">
                {/* Card 2: 厂商独立连接与模型档案 */}
                <div className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900 space-y-4">
                  <div className="flex items-center justify-between border-b border-slate-100 pb-3 dark:border-slate-800">
                    <div>
                      <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">连接与模型</h4>
                      <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                        独立保存至「{selectedProvider?.name || model.provider}」档案，切换厂商不会丢失已配置密钥。
                      </p>
                    </div>
                  </div>

                  <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                    <div>
                      <label htmlFor="model-url" className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">
                        Base URL
                      </label>
                      <input
                        id="model-url"
                        value={model.base_url}
                        maxLength={2048}
                        onChange={(event) => changeModel({ ...model, base_url: event.target.value })}
                        placeholder={selectedProvider?.default_base_url || DEFAULT_BASE_URL}
                        spellCheck={false}
                        className={`${MODEL_INPUT_CLASS} font-mono`}
                      />
                    </div>

                    <div>
                      <div className="mb-1.5 flex items-center justify-between gap-2">
                        <label htmlFor="model-key" className="text-xs font-medium text-slate-700 dark:text-slate-300">
                          API Key
                        </label>
                        {hasSavedKeyForProvider && (
                          <span className="text-[10px] text-emerald-600 dark:text-emerald-400">
                            留空保持已保存密钥
                          </span>
                        )}
                      </div>
                      <div className="relative">
                        <input
                          id="model-key"
                          type={showApiKey ? 'text' : 'password'}
                          autoComplete="new-password"
                          maxLength={4096}
                          value={apiKey}
                          onChange={(event) => {
                            changeModel(model)
                            setApiKey(event.target.value)
                          }}
                          placeholder={
                            hasSavedKeyForProvider
                              ? '留空保留已保存密钥'
                              : model.provider === 'ollama' || isLocalUrl
                              ? '本地模型通常无需填写'
                              : '输入 API Key'
                          }
                          className={`${MODEL_INPUT_CLASS} pr-9 font-mono`}
                        />
                        <button
                          type="button"
                          aria-label={showApiKey ? '隐藏 API Key' : '显示 API Key'}
                          onClick={() => setShowApiKey((prev) => !prev)}
                          className="absolute inset-y-0 right-0 flex w-9 cursor-pointer items-center justify-center text-slate-400 hover:text-slate-700 dark:text-slate-500 dark:hover:text-slate-200"
                        >
                          {showApiKey ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                        </button>
                      </div>
                    </div>
                  </div>

                  {isLocalUrl && (
                    <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-blue-100 bg-blue-50/60 px-3 py-2 text-[11px] text-blue-800 dark:border-blue-900/50 dark:bg-blue-950/25 dark:text-blue-300">
                      <span>
                        检测到本地环回地址：开发模式默认放行非特权端口（如 3245 / 8317 / 1234 / 11434），生产模式可在「网络代理」按需追加。
                      </span>
                      {onNavigateSection && (
                        <button
                          type="button"
                          onClick={() => onNavigateSection('network')}
                          className="shrink-0 cursor-pointer font-medium underline underline-offset-2 hover:opacity-80"
                        >
                          配置本地端口白名单 →
                        </button>
                      )}
                    </div>
                  )}

                  <div>
                    <div className="mb-1.5 flex items-center justify-between gap-2">
                      <label htmlFor="model-name" className="text-xs font-medium text-slate-700 dark:text-slate-300">
                        模型标识
                      </label>
                      <span id="model-choice-hint" className="text-[11px] text-slate-400 dark:text-slate-500">
                        支持远程拉取或手动输入
                      </span>
                    </div>
                    <ModelCombobox
                      value={model.model_name}
                      models={comboboxModels}
                      disabled={saving || testing}
                      invalid={errorField === 'model-name'}
                      inputClassName={MODEL_INPUT_CLASS}
                      fetching={fetchingModels}
                      fetchLabel="拉取远程模型"
                      onFetch={fetchModels}
                      onChange={(name) => {
                        changed()
                        setTestResult(null)
                        setModel({ ...model, model_name: name })
                      }}
                    />

                    {modelNotice && (
                      <div
                        role="status"
                        className="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-lg bg-slate-50 px-3 py-1.5 text-[11px] text-slate-600 dark:bg-slate-800/70 dark:text-slate-300"
                      >
                        <span className="break-all">{modelNotice}</span>
                        {mentionsLocalPortPolicy(modelNotice) && onNavigateSection && (
                          <button
                            type="button"
                            onClick={() => onNavigateSection('network')}
                            className="shrink-0 cursor-pointer font-medium text-blue-600 underline underline-offset-2 hover:opacity-80 dark:text-blue-400"
                          >
                            前往网络代理配置端口 →
                          </button>
                        )}
                      </div>
                    )}

                    {quickPickModels.length > 0 && (
                      <div className="mt-3 space-y-1.5">
                        <div className="flex items-center gap-1.5 text-[11px] text-slate-500 dark:text-slate-400">
                          <Sparkles className="h-3 w-3" />
                          <span>{availableModels.length > 0 ? '已拉取模型快捷切换' : '推荐模型快捷切换'}</span>
                        </div>
                        <div className="flex flex-wrap gap-1.5">
                          {quickPickModels.map((candidate) => {
                            const activeChip = candidate === model.model_name
                            return (
                              <button
                                key={candidate}
                                type="button"
                                onClick={() => {
                                  changed()
                                  setTestResult(null)
                                  setModel({ ...model, model_name: candidate })
                                }}
                                className={`cursor-pointer rounded-lg border px-2 py-1 font-mono text-[11px] transition-colors ${
                                  activeChip
                                    ? 'border-blue-500 bg-blue-50 font-medium text-blue-700 dark:border-blue-500/80 dark:bg-blue-950/40 dark:text-blue-300'
                                    : 'border-slate-200 bg-slate-50/70 text-slate-600 hover:border-slate-300 hover:bg-white hover:text-slate-900 dark:border-slate-700/80 dark:bg-slate-800/50 dark:text-slate-300 dark:hover:border-slate-600 dark:hover:text-slate-100'
                                }`}
                              >
                                {candidate}
                              </button>
                            )
                          })}
                        </div>
                      </div>
                    )}
                  </div>

                  <div className="grid grid-cols-1 gap-4 border-t border-slate-100 pt-4 dark:border-slate-800 md:grid-cols-2">
                    <div>
                      <label htmlFor="model-summary-name" className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">
                        摘要压缩模型（可选）
                      </label>
                      <input
                        id="model-summary-name"
                        type="text"
                        value={model.summary_model_name || ''}
                        maxLength={256}
                        placeholder="留空则复用主模型"
                        aria-invalid={errorField === 'model-summary-name'}
                        onChange={(event) => {
                          changed()
                          setModel({ ...model, summary_model_name: event.target.value })
                        }}
                        className={`${MODEL_INPUT_CLASS} font-mono`}
                      />
                    </div>
                    <div>
                      <label htmlFor="model-fallback-models" className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">
                        故障降级模型池（逗号分隔，最多 5 个）
                      </label>
                      <input
                        id="model-fallback-models"
                        type="text"
                        value={fallbackModelsText}
                        maxLength={1024}
                        placeholder="如 deepseek-chat, qwen-plus；留空关闭"
                        aria-invalid={errorField === 'model-fallback-models'}
                        onChange={(event) => {
                          const raw = event.target.value
                          changed()
                          setFallbackModelsText(raw)
                          const parsed = raw
                            .split(/[,，\n]/)
                            .map((s) => s.trim())
                            .filter(Boolean)
                          setModel({ ...model, fallback_models: parsed })
                        }}
                        className={`${MODEL_INPUT_CLASS} font-mono`}
                      />
                    </div>
                  </div>
                </div>

                {/* Card 3: 全局运行参数（跨厂商共用） */}
                <div className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900 space-y-4">
                  <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 pb-3 dark:border-slate-800">
                    <div className="flex items-center gap-2">
                      <SlidersHorizontal className="h-3.5 w-3.5 text-slate-500 dark:text-slate-400" />
                      <div>
                        <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">全局运行参数</h4>
                        <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                          控制推理随机度、执行轮数与上下文预算。
                        </p>
                      </div>
                    </div>
                    <span className="rounded-md bg-slate-100 px-2 py-0.5 text-[10px] font-medium text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                      全局生效 · 作用于所有厂商
                    </span>
                  </div>

                  <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
                    {(['temperature', 'max_steps'] as const).map((key) => {
                      const [, label, min, max, step] = limitMap[key]
                      return (
                        <div key={key}>
                          <label htmlFor={`model-${key}`} className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">
                            {label}
                            <span className="ml-1 text-[10px] font-normal text-slate-400">({min}~{max})</span>
                          </label>
                          <input
                            id={`model-${key}`}
                            type="number"
                            value={Number.isFinite(model[key]) ? model[key] : ''}
                            min={min}
                            max={max}
                            step={step}
                            aria-invalid={errorField === `model-${key}`}
                            onChange={(event) => {
                              changed()
                              setModel({ ...model, [key]: event.target.valueAsNumber })
                            }}
                            className={MODEL_INPUT_CLASS}
                          />
                        </div>
                      )
                    })}

                    <div>
                      <label
                        htmlFor="model-topic_idle_timeout_minutes"
                        className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300"
                      >
                        会话空闲归档 (分钟)
                        <span className="ml-1 text-[10px] font-normal text-slate-400">(0 关闭)</span>
                      </label>
                      <input
                        id="model-topic_idle_timeout_minutes"
                        type="number"
                        value={Number.isFinite(model.topic_idle_timeout_minutes) ? model.topic_idle_timeout_minutes : 240}
                        min={0}
                        max={10080}
                        step={10}
                        aria-invalid={errorField === 'model-topic_idle_timeout_minutes'}
                        onChange={(event) => {
                          changed()
                          setModel({ ...model, topic_idle_timeout_minutes: event.target.valueAsNumber })
                        }}
                        className={MODEL_INPUT_CLASS}
                      />
                    </div>
                  </div>

                  <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                    {(['context_budget', 'max_context_turns'] as const).map((key) => {
                      const [, label, min, max, step] = limitMap[key]
                      return (
                        <div key={key}>
                          <label htmlFor={`model-${key}`} className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">
                            {label}
                            <span className="ml-1 text-[10px] font-normal text-slate-400">({min}~{max})</span>
                          </label>
                          <input
                            id={`model-${key}`}
                            type="number"
                            value={Number.isFinite(model[key]) ? model[key] : ''}
                            min={min}
                            max={max}
                            step={step}
                            aria-invalid={errorField === `model-${key}`}
                            onChange={(event) => {
                              changed()
                              setModel({ ...model, [key]: event.target.valueAsNumber })
                            }}
                            className={MODEL_INPUT_CLASS}
                          />
                        </div>
                      )
                    })}
                  </div>
                </div>
              </fieldset>
            </div>
          </div>
        </section>
      ) : (
        <div className="flex-1 overflow-y-auto p-4 sm:p-6">
          <div className="w-full space-y-6 rounded-xl border border-slate-200/90 bg-white p-6 dark:border-slate-800 dark:bg-slate-900">
            {section === 'network' && (
              <CapabilitySettings
                catalog={catalog}
                draft={draft}
                page="web"
                onPageChange={() => onNavigateSection?.('network')}
                disabled={saving}
                errorField={errorField}
                defaultOpenDeployment
                hideCapabilityWebLink
                onChange={(next) => {
                  changed()
                  setDraft(next)
                }}
              />
            )}

            {section === 'security' && (
              <>
                <CapabilitySettings
                  catalog={catalog}
                  draft={draft}
                  page="capabilities"
                  onPageChange={() => onNavigateSection?.('network')}
                  disabled={saving}
                  errorField={errorField}
                  hideCapabilityWebLink
                  onChange={(next) => {
                    changed()
                    setDraft(next)
                  }}
                />
                <div className="border-t border-slate-200 pt-5 dark:border-slate-800">
                  <PlatformSecuritySettings />
                </div>
              </>
            )}
          </div>
        </div>
      )}

      {/* 底部统一状态与保存条 */}
      <div className="shrink-0 border-t border-slate-200 bg-white px-4 sm:px-6 py-3.5 dark:border-slate-800 dark:bg-slate-900">
        <div className="flex w-full flex-wrap items-center justify-between gap-3">
          <div aria-live="polite" className="min-w-0 flex-1 text-sm">
            {saving ? (
              <span className="inline-flex items-center gap-2 text-slate-500 dark:text-slate-400">
                <Loader2 className="h-4 w-4 animate-spin" />
                {activating ? '正在切换全局默认模型……' : '正在保存配置……'}
              </span>
            ) : error ? (
              <span role="alert" className="text-rose-600 dark:text-rose-400">
                {error}
                {conflict ? '（配置已被其他管理员更新，请重新载入）' : ''}
              </span>
            ) : notice ? (
              <span role="status" className="text-emerald-700 dark:text-emerald-400">
                {notice}
              </span>
            ) : section === 'model' && !isViewingActiveProvider && viewedProviderDirty ? (
              <span className="text-amber-700 dark:text-amber-400">
                正在编辑「{selectedProvider?.name || model.provider}」未保存更改；仅保存档案不会切换全局默认模型
              </span>
            ) : modelBarDirty ? (
              <span className="text-slate-500 dark:text-slate-400">有未保存的全局配置更改</span>
            ) : (
              <span className="text-xs text-slate-400 dark:text-slate-500">当前设置已与服务端同步</span>
            )}
          </div>
          <div className="ml-auto flex items-center gap-2">
            {(modelBarDirty || dirtyProviderIds.size > 0 || conflict || error) && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={saving}
                onClick={() => (modelBarDirty || dirtyProviderIds.size > 0 ? setConfirmReload(true) : performReload())}
              >
                <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
                重新载入
              </Button>
            )}
            <Button
              type="button"
              size="sm"
              disabled={saving || testing || !modelBarDirty || conflict}
              onClick={() =>
                void save(
                  section === 'model' && !isViewingActiveProvider
                    ? { activate: false }
                    : { activate: true },
                )
              }
            >
              {saving && !activating && <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />}
              {saveButtonLabel}
            </Button>
          </div>
        </div>
      </div>

      {confirmReload && (
        <ConfirmationDialog
          title="重新载入并放弃更改？"
          description="将从服务器重新读取最新全局配置，并放弃当前未保存的修改。"
          confirmLabel="放弃并重新载入"
          destructive
          onCancel={() => setConfirmReload(false)}
          onConfirm={() => {
            setConfirmReload(false)
            performReload()
          }}
        />
      )}
    </div>
  )
}
