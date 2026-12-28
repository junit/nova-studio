import { useEffect, useMemo, useRef, useState } from 'react'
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
import { SegmentedControl } from '@/components/ui/segmented-control'
import { Switch } from '@/components/ui/switch'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import {
  usePlatformGovernanceForm,
  type ProviderOption,
} from '@/hooks/usePlatformGovernanceForm'
import { modelLimits } from '@/lib/agent-settings'
import { DEFAULT_BASE_URL } from '@/lib/defaults'
import { CapabilitySettings } from './CapabilitySettings'
import { ModelCombobox } from './ModelCombobox'
import { type WebSearchSettingsCardHandle } from './WebSearchSettingsCard'
import {
  PlatformSecuritySettings,
  type PlatformSecuritySettingsHandle,
} from './PlatformSecuritySettings'

import { ModelManagementPanel } from '../settings/models/ModelManagementPanel'
import { SettingsPageShell, SettingsStickyFooter } from '../settings/SettingsPageShell'
import { SETTINGS_SECTION_META } from '../settings/settingsNavMeta'

export type PlatformGovernanceSection = 'model' | 'network' | 'security'

const MODEL_INPUT_CLASS =
  'h-9 w-full rounded-xl border border-slate-200 bg-white px-3 text-xs text-slate-900 transition-colors placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/20 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:placeholder:text-slate-500'

const EMBEDDING_PRESET_MODELS = [
  'text-embedding-3-small',
  'text-embedding-3-large',
  'BAAI/bge-m3',
  'Pro/BAAI/bge-m3',
  'Qwen/Qwen3-Embedding-8B',
  'nomic-embed-text',
]

const RERANK_PRESET_MODELS = [
  'BAAI/bge-reranker-v2-m3',
  'Pro/BAAI/bge-reranker-v2-m3',
  'Qwen/Qwen3-Reranker-8B',
  'gte-rerank-v2',
  'rerank-v3.5',
]

const VISION_PRESET_MODELS = [
  'gpt-4o-mini',
  'glm-4v-flash',
  'qwen2.5-vl-7b-instruct',
  'gemini-2.5-flash',
  'Pro/Qwen/Qwen2.5-VL-7B-Instruct',
]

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

export function PlatformGovernancePanel(props: {
  section: PlatformGovernanceSection
  onNavigateSection?: (next: PlatformGovernanceSection) => void
  onDirtyChange?: (dirty: boolean) => void
}) {
  if (props.section === 'model') {
    return (
      <ModelManagementPanel
        onNavigateSection={props.onNavigateSection}
        onDirtyChange={props.onDirtyChange}
      />
    )
  }
  return <PlatformNetworkSecurityPanel {...props} />
}

function PlatformNetworkSecurityPanel({
  section,
  onNavigateSection,
  onDirtyChange,
}: {
  section: PlatformGovernanceSection
  onNavigateSection?: (next: PlatformGovernanceSection) => void
  onDirtyChange?: (dirty: boolean) => void
}) {
  const [confirmReload, setConfirmReload] = useState(false)
  const [showApiKey, setShowApiKey] = useState(false)
  const [providerQuery, setProviderQuery] = useState('')
  const securityRef = useRef<PlatformSecuritySettingsHandle>(null)
  const webSearchRef = useRef<WebSearchSettingsCardHandle>(null)
  const [securityDirty, setSecurityDirty] = useState(false)
  const [webSearchDirty, setWebSearchDirty] = useState(false)
  const [savingSecurity, setSavingSecurity] = useState(false)
  const [savingWebSearch, setSavingWebSearch] = useState(false)
  const [securityNotice, setSecurityNotice] = useState<{ ok: boolean; text: string } | null>(null)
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
    embeddingApiKey,
    setEmbeddingApiKey,
    rerankApiKey,
    setRerankApiKey,
    visionApiKey,
    setVisionApiKey,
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
    testingRagKind,
    ragTestResult,
    clearRagTestResult,
    testRagConnection,
    ragModels,
    fetchingRagModels,
    ragModelNotice,
    fetchRagModels,
    clearRagModels,
    isViewingActiveProvider,
    viewedProviderDirty,
    dirtyProviderIds,
    policyDirty,
    deploymentDirty,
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

  useEffect(() => {
    onDirtyChange?.(
      Boolean(viewedProviderDirty || dirtyProviderIds.size > 0 || policyDirty || deploymentDirty || securityDirty || webSearchDirty),
    )
  }, [viewedProviderDirty, dirtyProviderIds.size, policyDirty, deploymentDirty, securityDirty, webSearchDirty, onDirtyChange])

  useEffect(() => {
    if (section !== 'security') {
      setSecurityNotice(null)
    }
  }, [section])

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
          模型配置、网络访问与安全策略仅对管理员开放。如需调整联系系统管理员处理。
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
  const isBusySaving = saving || savingSecurity || savingWebSearch
  const modelBarDirty = viewedProviderDirty || policyDirty || deploymentDirty
  const hasSecurityPending = section === 'security' && securityDirty
  const hasWebSearchPending = section === 'network' && webSearchDirty
  const canSave = modelBarDirty || hasSecurityPending || hasWebSearchPending
  const saveButtonLabel =
    isBusySaving && !activating
      ? '保存中…'
      : section === 'model' && !isViewingActiveProvider && viewedProviderDirty
      ? `保存「${selectedProvider?.name || model.provider}」配置`
      : '保存更改'

  async function handleUnifiedSave() {
    if (isBusySaving) return
    setSecurityNotice(null)
    const shouldSaveGov = modelBarDirty
    const shouldSaveSec = section === 'security' && securityDirty
    const shouldSaveWebSearch = section === 'network' && webSearchDirty
    if (shouldSaveGov) {
      await save(
        !isViewingActiveProvider
          ? { activate: false }
          : { activate: true },
      )
    }
    if (shouldSaveWebSearch && webSearchRef.current) {
      setSavingWebSearch(true)
      try {
        await webSearchRef.current.save()
      } finally {
        setSavingWebSearch(false)
      }
    }
    if (shouldSaveSec && securityRef.current) {
      setSavingSecurity(true)
      try {
        const ok = await securityRef.current.save()
        if (!shouldSaveGov) {
          setSecurityNotice(
            ok
              ? { ok: true, text: '安全策略已保存。' }
              : { ok: false, text: '部分安全策略保存失败，请查看卡片内提示。' },
          )
        } else if (!ok) {
          setSecurityNotice({ ok: false, text: '能力权限已处理，部分安全规则保存失败，请查看卡片内提示。' })
        }
      } finally {
        setSavingSecurity(false)
      }
    }
  }

  function handleUnifiedReload() {
    setSecurityNotice(null)
    performReload()
    if (section === 'security') {
      securityRef.current?.reload()
    }
  }

  const pageHeader =
    section === 'network'
      ? {
          title: SETTINGS_SECTION_META.network.label,
          description: SETTINGS_SECTION_META.network.description,
        }
      : {
          title: SETTINGS_SECTION_META.security.label,
          description: SETTINGS_SECTION_META.security.description,
        }

  const footerNode = (
    <SettingsStickyFooter
      status={
        isBusySaving ? (
          <span className="inline-flex items-center gap-2 text-slate-500 dark:text-slate-400">
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
            {activating ? '正在切换全局默认模型……' : '正在保存配置……'}
          </span>
        ) : error ? (
          <span role="alert" className="text-rose-600 dark:text-rose-400">
            {error}
            {conflict ? '（配置已被其他管理员更新，请重新载入）' : ''}
          </span>
        ) : securityNotice ? (
          <span
            role={securityNotice.ok ? 'status' : 'alert'}
            className={securityNotice.ok ? 'text-emerald-700 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'}
          >
            {securityNotice.text}
          </span>
        ) : notice ? (
          <span role="status" className="text-emerald-700 dark:text-emerald-400">
            {notice}
          </span>
        ) : section === 'model' && !isViewingActiveProvider && viewedProviderDirty ? (
          <span className="text-amber-700 dark:text-amber-400">
            正在编辑「{selectedProvider?.name || model.provider}」或全局参数未保存；仅保存档案不会切换全局默认模型
          </span>
        ) : canSave ? (
          <span className="text-amber-700 dark:text-amber-400">有未保存的全局配置更改</span>
        ) : (
          <span className="text-slate-400 dark:text-slate-500">当前设置已与服务端同步</span>
        )
      }
      actions={
        <>
          {(canSave || dirtyProviderIds.size > 0 || conflict || error) && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={isBusySaving}
              onClick={() => (canSave || dirtyProviderIds.size > 0 ? setConfirmReload(true) : handleUnifiedReload())}
              className="h-8 text-xs cursor-pointer"
            >
              <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
              重新载入
            </Button>
          )}
          <Button
            type="button"
            size="sm"
            disabled={isBusySaving || testing || !canSave || conflict}
            onClick={() => void handleUnifiedSave()}
            className="h-8 text-xs cursor-pointer"
          >
            {isBusySaving && !activating && <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />}
            {saveButtonLabel}
          </Button>
        </>
      }
    />
  )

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
            <div className="mx-auto max-w-5xl space-y-4">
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
                        前往网络访问配置端口 →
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
                        检测到本地环回地址：开发模式默认放行非特权端口（如 3245 / 8317 / 1234 / 11434），生产模式可在「网络访问」按需追加。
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
                            前往网络访问配置端口 →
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
                      <label htmlFor="model-api-protocol" className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">
                        接口协议 (API Protocol)
                      </label>
                      <select
                        id="model-api-protocol"
                        value={model.api_protocol || 'auto'}
                        onChange={(event) => {
                          changed()
                          setModel({ ...model, api_protocol: event.target.value as any })
                        }}
                        className={MODEL_INPUT_CLASS}
                      >
                        <option value="auto">自动识别（推荐）</option>
                        <option value="openai-completions">OpenAI Completions</option>
                        <option value="openai-responses">OpenAI Responses</option>
                        <option value="anthropic-messages">Anthropic Messages</option>
                        <option value="google-generative-ai">Google Gemini</option>
                      </select>
                      <p className="mt-1 text-[10px] leading-4 text-slate-400">
                        直连官方 Claude / Gemini / Responses 自动启用原生缓存与思考签名回放。
                      </p>
                    </div>
                    <div>
                      <label className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">
                        思考强度 (Reasoning Effort)
                      </label>
                      <SegmentedControl
                        ariaLabel="思考强度"
                        size="sm"
                        fullWidth
                        value={(model.reasoning_effort || 'default') as 'default' | 'off' | 'low' | 'medium' | 'high'}
                        disabled={saving || testing}
                        onChange={(val) => {
                          changed()
                          setModel({ ...model, reasoning_effort: val })
                        }}
                        options={[
                          { value: 'default', label: '默认' },
                          { value: 'off', label: '关闭' },
                          { value: 'low', label: '轻度' },
                          { value: 'medium', label: '中度' },
                          { value: 'high', label: '深度' },
                        ]}
                      />
                      <p className="mt-1 text-[10px] leading-4 text-slate-400">
                        自动按厂商/模型族翻译参数；不支持的网关会自动无感降级。
                      </p>
                    </div>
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

                {/* Card 4: 知识库检索模型（Embedding / Rerank） */}
                <div className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900 space-y-4">
                  <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 pb-3 dark:border-slate-800">
                    <div>
                      <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">知识库检索模型（混合 RAG）</h4>
                      <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                        启用后自动升级为 BM25 + 向量语义 RRF 混合召回；可直接复用全局默认或任意已配置厂商（免重复填地址与密钥），并支持远程拉取模型。异常时自动降级为 BM25。
                      </p>
                    </div>
                    <span className="rounded-md bg-slate-100 px-2 py-0.5 text-[10px] font-medium text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                      全局生效 · 可选增强
                    </span>
                  </div>

                  <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                    {([
                      {
                        kind: 'embedding' as const,
                        title: '向量模型 (Embedding)',
                        switchLabel: '启用向量模型',
                        placeholder: '如 text-embedding-3-small / BAAI/bge-m3',
                        presets: EMBEDDING_PRESET_MODELS,
                      },
                      {
                        kind: 'rerank' as const,
                        title: '重排模型 (Rerank)',
                        switchLabel: '启用重排模型',
                        placeholder: '如 BAAI/bge-reranker-v2-m3',
                        presets: RERANK_PRESET_MODELS,
                      },
                    ]).map(({ kind, title, switchLabel, placeholder, presets }) => {
                      const isEmbedding = kind === 'embedding'
                      const sub = isEmbedding ? model.embedding : model.rerank
                      const rawKey = isEmbedding ? embeddingApiKey : rerankApiKey
                      const setRawKey = isEmbedding ? setEmbeddingApiKey : setRerankApiKey
                      const rawProvider = (sub?.provider || '').trim()
                      const rawBaseUrl = (sub?.base_url || '').trim()
                      const sourceValue = rawProvider || (rawBaseUrl ? 'custom' : '')
                      const isCustom = sourceValue.toLowerCase() === 'custom'
                      const reusableProviders = providerOptions.filter(
                        (p) => configuredProviderIds.has(p.id) && p.id !== savedModel?.provider,
                      )
                      const selectedReuseOption = sourceValue && !isCustom
                        ? providerOptions.find((p) => p.id === sourceValue)
                        : activeDefaultProvider
                      const selectedReuseSaved = sourceValue && !isCustom
                        ? savedModel?.provider_profiles?.[sourceValue]
                        : savedModel
                      const reuseHost = (() => {
                        const url = selectedReuseSaved?.base_url || selectedReuseOption?.default_base_url || ''
                        if (!url) return ''
                        try {
                          return new URL(url).host
                        } catch {
                          return url
                        }
                      })()
                      const mergedOptions = [...new Set([...ragModels[kind], ...presets])]
                      const updateSub = (patch: Partial<{ enabled: boolean; provider: string; model_name: string; base_url: string; top_n: number }>) => {
                        changed()
                        clearRagTestResult(kind)
                        if (isEmbedding) {
                          setModel({
                            ...model,
                            embedding: {
                              enabled: Boolean(model.embedding?.enabled),
                              provider: model.embedding?.provider || '',
                              model_name: model.embedding?.model_name || '',
                              base_url: model.embedding?.base_url || '',
                              api_key_masked: model.embedding?.api_key_masked,
                              has_api_key: model.embedding?.has_api_key,
                              ...patch,
                            },
                          })
                        } else {
                          setModel({
                            ...model,
                            rerank: {
                              enabled: Boolean(model.rerank?.enabled),
                              provider: model.rerank?.provider || '',
                              model_name: model.rerank?.model_name || '',
                              base_url: model.rerank?.base_url || '',
                              top_n: model.rerank?.top_n ?? 4,
                              api_key_masked: model.rerank?.api_key_masked,
                              has_api_key: model.rerank?.has_api_key,
                              ...patch,
                            },
                          })
                        }
                      }

                      return (
                        <div
                          key={kind}
                          className="space-y-3 rounded-xl border border-slate-200/80 bg-slate-50/40 p-3.5 dark:border-slate-800 dark:bg-slate-950/40"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-xs font-semibold text-slate-800 dark:text-slate-100">{title}</span>
                            <div className="inline-flex items-center gap-1.5 text-[11px] text-slate-600 dark:text-slate-300">
                              <span>启用</span>
                              <Switch
                                id={`${kind}-enabled`}
                                size="sm"
                                aria-label={switchLabel}
                                checked={Boolean(sub?.enabled)}
                                disabled={saving || testing}
                                onCheckedChange={(checked) => updateSub({ enabled: checked })}
                              />
                            </div>
                          </div>

                          <div>
                            <label htmlFor={`${kind}-provider`} className="mb-1 block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                              接入来源
                            </label>
                            <select
                              id={`${kind}-provider`}
                              value={sourceValue}
                              onChange={(event) => {
                                const nextSource = event.target.value
                                clearRagModels(kind)
                                if (nextSource !== 'custom') {
                                  setRawKey('')
                                  updateSub({ provider: nextSource, base_url: '' })
                                } else {
                                  updateSub({ provider: 'custom' })
                                }
                              }}
                              className={MODEL_INPUT_CLASS}
                            >
                              <option value="">
                                复用当前全局默认（{activeDefaultProvider?.name || savedModel?.provider || '未设置'}）
                              </option>
                              {reusableProviders.map((opt) => (
                                <option key={opt.id} value={opt.id}>
                                  复用已配置厂商 · {opt.name}
                                </option>
                              ))}
                              <option value="custom">自定义接口地址与密钥</option>
                            </select>
                          </div>

                          {!isCustom ? (
                            <div className="flex items-center gap-1.5 rounded-lg border border-slate-200/70 bg-white/80 px-2.5 py-2 text-[11px] text-slate-600 dark:border-slate-800 dark:bg-slate-900/70 dark:text-slate-300">
                              <KeyRound className="h-3.5 w-3.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
                              <span className="truncate">
                                复用「{selectedReuseOption?.name || sourceValue || '默认厂商'}」
                                {reuseHost ? ` (${reuseHost})` : ''} 的接口地址与已保存密钥
                              </span>
                            </div>
                          ) : (
                            <>
                              <div>
                                <label htmlFor={`${kind}-base-url`} className="mb-1 block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                                  Base URL
                                </label>
                                <input
                                  id={`${kind}-base-url`}
                                  type="text"
                                  value={rawBaseUrl}
                                  maxLength={2048}
                                  placeholder="如 https://api.siliconflow.cn/v1"
                                  aria-invalid={errorField === `${kind}-base-url`}
                                  onChange={(event) => {
                                    clearRagModels(kind)
                                    updateSub({ provider: 'custom', base_url: event.target.value })
                                  }}
                                  className={`${MODEL_INPUT_CLASS} font-mono`}
                                />
                              </div>
                              <div>
                                <label htmlFor={`${kind}-api-key`} className="mb-1 block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                                  API Key
                                  {sub?.has_api_key && (
                                    <span className="ml-1.5 font-normal text-emerald-600 dark:text-emerald-400">
                                      已保存 {sub.api_key_masked || '密钥'}
                                    </span>
                                  )}
                                </label>
                                <input
                                  id={`${kind}-api-key`}
                                  type="password"
                                  autoComplete="new-password"
                                  value={rawKey}
                                  maxLength={4096}
                                  placeholder={sub?.has_api_key ? '留空保持已保存密钥' : '输入 API Key（本地模型可留空）'}
                                  aria-invalid={errorField === `${kind}-api-key`}
                                  onChange={(event) => {
                                    changed()
                                    clearRagTestResult(kind)
                                    setRawKey(event.target.value)
                                  }}
                                  className={`${MODEL_INPUT_CLASS} font-mono`}
                                />
                              </div>
                            </>
                          )}

                          <div className={isEmbedding ? '' : 'grid grid-cols-1 gap-3 sm:grid-cols-[1fr_84px]'}>
                            <div>
                              <div className="mb-1 flex items-center justify-between gap-2">
                                <label htmlFor={`${kind}-model-name`} className="block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                                  模型标识
                                </label>
                                <span id={`${kind}-model-hint`} className="text-[10px] text-slate-400">
                                  可远程拉取或手动输入
                                </span>
                              </div>
                              <ModelCombobox
                                inputId={`${kind}-model-name`}
                                listboxId={`${kind}-models`}
                                describedBy={`${kind}-model-hint`}
                                value={sub?.model_name || ''}
                                models={mergedOptions}
                                disabled={saving || testing}
                                invalid={errorField === `${kind}-model-name`}
                                inputClassName={MODEL_INPUT_CLASS}
                                fetching={fetchingRagModels[kind]}
                                fetchLabel="拉取模型"
                                placeholder={placeholder}
                                onFetch={() => void fetchRagModels(kind)}
                                onChange={(name) => updateSub({ model_name: name })}
                              />
                            </div>
                            {!isEmbedding && (
                              <div>
                                <label htmlFor="rerank-top-n" className="mb-1 block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                                  Top N
                                </label>
                                <input
                                  id="rerank-top-n"
                                  type="number"
                                  min={1}
                                  max={20}
                                  value={Number.isFinite(model.rerank?.top_n) ? model.rerank?.top_n : 4}
                                  aria-invalid={errorField === 'rerank-top-n'}
                                  onChange={(event) => updateSub({ top_n: event.target.valueAsNumber })}
                                  className={`${MODEL_INPUT_CLASS} font-mono`}
                                />
                              </div>
                            )}
                          </div>

                          {ragModelNotice[kind] && (
                            <div
                              role="status"
                              className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-white/80 px-2.5 py-1.5 text-[11px] text-slate-600 dark:bg-slate-900/70 dark:text-slate-300"
                            >
                              <span className="break-all">{ragModelNotice[kind]}</span>
                              {mentionsLocalPortPolicy(ragModelNotice[kind]) && onNavigateSection && (
                                <button
                                  type="button"
                                  onClick={() => onNavigateSection('network')}
                                  className="shrink-0 cursor-pointer font-medium text-blue-600 underline underline-offset-2 hover:opacity-80 dark:text-blue-400"
                                >
                                  前往网络访问配置端口 →
                                </button>
                              )}
                            </div>
                          )}

                          <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              disabled={saving || testingRagKind !== null || !(sub?.model_name || '').trim()}
                              onClick={() => void testRagConnection(kind)}
                              className="h-7 gap-1.5 rounded-lg px-2.5 text-[11px] cursor-pointer"
                            >
                              {testingRagKind === kind ? (
                                <Loader2 className="h-3 w-3 animate-spin" />
                              ) : (
                                <Activity className="h-3 w-3" />
                              )}
                              <span>{testingRagKind === kind ? '测试中...' : '测试连通'}</span>
                            </Button>
                            {ragTestResult[kind] && (
                              <span
                                className={`flex items-center gap-1 text-[11px] ${
                                  ragTestResult[kind]!.ok
                                    ? 'text-emerald-700 dark:text-emerald-300'
                                    : 'text-rose-700 dark:text-rose-300'
                                }`}
                              >
                                {ragTestResult[kind]!.ok ? (
                                  <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
                                ) : (
                                  <XCircle className="h-3.5 w-3.5 shrink-0" />
                                )}
                                <span className="break-all">{ragTestResult[kind]!.message}</span>
                              </span>
                            )}
                          </div>
                        </div>
                      )
                    })}
                  </div>
                </div>

                {/* Card 5: 视觉旁路模型（VLM 读图桥接） */}
                {(() => {
                  const sub = model.vision
                  const rawProvider = (sub?.provider || '').trim()
                  const rawBaseUrl = (sub?.base_url || '').trim()
                  const sourceValue = rawProvider || (rawBaseUrl ? 'custom' : '')
                  const isCustom = sourceValue.toLowerCase() === 'custom'
                  const reusableProviders = providerOptions.filter(
                    (p) => configuredProviderIds.has(p.id) && p.id !== savedModel?.provider,
                  )
                  const selectedReuseOption = sourceValue && !isCustom
                    ? providerOptions.find((p) => p.id === sourceValue)
                    : activeDefaultProvider
                  const selectedReuseSaved = sourceValue && !isCustom
                    ? savedModel?.provider_profiles?.[sourceValue]
                    : savedModel
                  const reuseHost = (() => {
                    const url = selectedReuseSaved?.base_url || selectedReuseOption?.default_base_url || ''
                    if (!url) return ''
                    try {
                      return new URL(url).host
                    } catch {
                      return url
                    }
                  })()
                  const mergedOptions = [...new Set([...ragModels.vision, ...VISION_PRESET_MODELS])]
                  const updateVision = (
                    patch: Partial<{
                      enabled: boolean
                      provider: string
                      model_name: string
                      base_url: string
                      api_protocol: 'auto' | 'openai-completions' | 'openai-responses' | 'anthropic-messages' | 'google-generative-ai'
                    }>,
                  ) => {
                    changed()
                    clearRagTestResult('vision')
                    setModel({
                      ...model,
                      vision: {
                        enabled: Boolean(model.vision?.enabled),
                        provider: model.vision?.provider || '',
                        model_name: model.vision?.model_name || '',
                        base_url: model.vision?.base_url || '',
                        api_protocol: model.vision?.api_protocol || 'auto',
                        api_key_masked: model.vision?.api_key_masked,
                        has_api_key: model.vision?.has_api_key,
                        ...patch,
                      },
                    })
                  }

                  return (
                    <div className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900 space-y-4">
                      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 pb-3 dark:border-slate-800">
                        <div>
                          <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">视觉旁路模型（VLM 读图桥接）</h4>
                          <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                            当主模型不支持原生图片输入（如纯文本推理模型）时，自动调用 VLM 提取报错堆栈、曲线趋势与界面信息；同时赋能智能体 `inspect_image` 工具自检截图与图表。
                          </p>
                        </div>
                        <div className="inline-flex items-center gap-2 text-[11px] text-slate-600 dark:text-slate-300">
                          <span>启用</span>
                          <Switch
                            id="vision-enabled"
                            size="sm"
                            aria-label="启用视觉旁路模型"
                            checked={Boolean(sub?.enabled)}
                            disabled={saving || testing}
                            onCheckedChange={(checked) => updateVision({ enabled: checked })}
                          />
                        </div>
                      </div>

                      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                        <div className="space-y-3">
                          <div>
                            <label htmlFor="vision-provider" className="mb-1 block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                              接入来源
                            </label>
                            <select
                              id="vision-provider"
                              value={sourceValue}
                              onChange={(event) => {
                                const nextSource = event.target.value
                                clearRagModels('vision')
                                if (nextSource !== 'custom') {
                                  setVisionApiKey('')
                                  updateVision({ provider: nextSource, base_url: '' })
                                } else {
                                  updateVision({ provider: 'custom' })
                                }
                              }}
                              className={MODEL_INPUT_CLASS}
                            >
                              <option value="">
                                复用当前全局默认（{activeDefaultProvider?.name || savedModel?.provider || '未设置'}）
                              </option>
                              {reusableProviders.map((opt) => (
                                <option key={opt.id} value={opt.id}>
                                  复用已配置厂商 · {opt.name}
                                </option>
                              ))}
                              <option value="custom">自定义接口地址与密钥</option>
                            </select>
                          </div>

                          {!isCustom ? (
                            <div className="flex items-center gap-1.5 rounded-lg border border-slate-200/70 bg-slate-50/60 px-2.5 py-2 text-[11px] text-slate-600 dark:border-slate-800 dark:bg-slate-950/40 dark:text-slate-300">
                              <KeyRound className="h-3.5 w-3.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
                              <span className="truncate">
                                复用「{selectedReuseOption?.name || sourceValue || '默认厂商'}」
                                {reuseHost ? ` (${reuseHost})` : ''} 的接口地址与已保存密钥
                              </span>
                            </div>
                          ) : (
                            <div className="space-y-2.5">
                              <div>
                                <label htmlFor="vision-base-url" className="mb-1 block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                                  Base URL
                                </label>
                                <input
                                  id="vision-base-url"
                                  type="text"
                                  value={rawBaseUrl}
                                  maxLength={2048}
                                  placeholder="如 https://open.bigmodel.cn/api/paas/v4"
                                  aria-invalid={errorField === 'vision-base-url'}
                                  onChange={(event) => {
                                    clearRagModels('vision')
                                    updateVision({ provider: 'custom', base_url: event.target.value })
                                  }}
                                  className={`${MODEL_INPUT_CLASS} font-mono`}
                                />
                              </div>
                              <div>
                                <label htmlFor="vision-api-key" className="mb-1 block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                                  API Key
                                  {sub?.has_api_key && (
                                    <span className="ml-1.5 font-normal text-emerald-600 dark:text-emerald-400">
                                      已保存 {sub.api_key_masked || '密钥'}
                                    </span>
                                  )}
                                </label>
                                <input
                                  id="vision-api-key"
                                  type="password"
                                  autoComplete="new-password"
                                  value={visionApiKey}
                                  maxLength={4096}
                                  placeholder={sub?.has_api_key ? '留空保持已保存密钥' : '输入 API Key（本地模型可留空）'}
                                  aria-invalid={errorField === 'vision-api-key'}
                                  onChange={(event) => {
                                    changed()
                                    clearRagTestResult('vision')
                                    setVisionApiKey(event.target.value)
                                  }}
                                  className={`${MODEL_INPUT_CLASS} font-mono`}
                                />
                              </div>
                            </div>
                          )}
                        </div>

                        <div className="space-y-3">
                          <div className="grid grid-cols-1 gap-3 sm:grid-cols-[1fr_140px]">
                            <div>
                              <div className="mb-1 flex items-center justify-between gap-2">
                                <label htmlFor="vision-model-name" className="block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                                  视觉模型标识
                                </label>
                                <span id="vision-model-hint" className="text-[10px] text-slate-400">
                                  可远程拉取
                                </span>
                              </div>
                              <ModelCombobox
                                inputId="vision-model-name"
                                listboxId="vision-models"
                                describedBy="vision-model-hint"
                                value={sub?.model_name || ''}
                                models={mergedOptions}
                                disabled={saving || testing}
                                invalid={errorField === 'vision-model-name'}
                                inputClassName={MODEL_INPUT_CLASS}
                                fetching={fetchingRagModels.vision}
                                fetchLabel="拉取模型"
                                placeholder="如 glm-4v-flash / gpt-4o-mini"
                                onFetch={() => void fetchRagModels('vision')}
                                onChange={(name) => updateVision({ model_name: name })}
                              />
                            </div>
                            <div>
                              <label htmlFor="vision-protocol" className="mb-1 block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                                协议
                              </label>
                              <select
                                id="vision-protocol"
                                value={sub?.api_protocol || 'auto'}
                                onChange={(event) =>
                                  updateVision({
                                    api_protocol: event.target.value as 'auto' | 'openai-completions' | 'openai-responses' | 'anthropic-messages' | 'google-generative-ai',
                                  })
                                }
                                className={MODEL_INPUT_CLASS}
                              >
                                <option value="auto">自动识别</option>
                                <option value="openai-completions">OpenAI 兼容</option>
                                <option value="anthropic-messages">Anthropic</option>
                                <option value="google-generative-ai">Gemini</option>
                              </select>
                            </div>
                          </div>

                          {ragModelNotice.vision && (
                            <div
                              role="status"
                              className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-slate-50 px-2.5 py-1.5 text-[11px] text-slate-600 dark:bg-slate-800/70 dark:text-slate-300"
                            >
                              <span className="break-all">{ragModelNotice.vision}</span>
                              {mentionsLocalPortPolicy(ragModelNotice.vision) && onNavigateSection && (
                                <button
                                  type="button"
                                  onClick={() => onNavigateSection('network')}
                                  className="shrink-0 cursor-pointer font-medium text-blue-600 underline underline-offset-2 hover:opacity-80 dark:text-blue-400"
                                >
                                  前往网络访问配置端口 →
                                </button>
                              )}
                            </div>
                          )}

                          <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              disabled={saving || testingRagKind !== null || !(sub?.model_name || '').trim()}
                              onClick={() => void testRagConnection('vision')}
                              className="h-7 gap-1.5 rounded-lg px-2.5 text-[11px] cursor-pointer"
                            >
                              {testingRagKind === 'vision' ? (
                                <Loader2 className="h-3 w-3 animate-spin" />
                              ) : (
                                <Activity className="h-3 w-3" />
                              )}
                              <span>{testingRagKind === 'vision' ? '测试中...' : '测试视觉连通'}</span>
                            </Button>
                            {ragTestResult.vision && (
                              <span
                                className={`flex items-center gap-1 text-[11px] ${
                                  ragTestResult.vision.ok
                                    ? 'text-emerald-700 dark:text-emerald-300'
                                    : 'text-rose-700 dark:text-rose-300'
                                }`}
                              >
                                {ragTestResult.vision.ok ? (
                                  <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
                                ) : (
                                  <XCircle className="h-3.5 w-3.5 shrink-0" />
                                )}
                                <span className="break-all">{ragTestResult.vision.message}</span>
                              </span>
                            )}
                          </div>
                        </div>
                      </div>
                    </div>
                  )
                })()}
              </fieldset>
            </div>
          </div>
        </section>
      ) : (
        <SettingsPageShell
          title={pageHeader.title}
          description={pageHeader.description}
          footer={footerNode}
        >
          <div className="space-y-4">
            {section === 'network' && (
              <CapabilitySettings
                catalog={catalog}
                draft={draft}
                page="web"
                onPageChange={() => onNavigateSection?.('network')}
                disabled={isBusySaving}
                errorField={errorField}
                defaultOpenDeployment={typeof window !== 'undefined' && window.location.hash.toLowerCase() === '#network-settings'}
                hideCapabilityWebLink
                webSearchRef={webSearchRef}
                onWebSearchDirtyChange={setWebSearchDirty}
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
                  disabled={isBusySaving}
                  errorField={errorField}
                  hideCapabilityWebLink
                  onChange={(next) => {
                    changed()
                    setDraft(next)
                  }}
                />
                <PlatformSecuritySettings
                  ref={securityRef}
                  disabled={isBusySaving}
                  managedByParent
                  onDirtyChange={setSecurityDirty}
                />
              </>
            )}
          </div>
        </SettingsPageShell>
      )}

      {section === 'model' && footerNode}

      {confirmReload && (
        <ConfirmationDialog
          title="重新载入并放弃更改？"
          description="将从服务器重新读取最新全局配置，并放弃当前未保存的修改。"
          confirmLabel="放弃并重新载入"
          destructive
          onCancel={() => setConfirmReload(false)}
          onConfirm={() => {
            setConfirmReload(false)
            handleUnifiedReload()
          }}
        />
      )}
    </div>
  )
}
