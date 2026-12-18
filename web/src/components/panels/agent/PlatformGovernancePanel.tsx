import { useEffect, useRef, useState } from 'react'
import { Loader2, RefreshCw, ShieldAlert } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import {
  capabilityDraft,
  deploymentChanged,
  modelChanged,
  modelLimits,
  policyChanged,
  saveSettings,
  SettingsRequestError,
  settingsRequest,
  SettingsSaveError,
  SettingsValidationError,
  type CapabilityCatalog,
  type CapabilityDraft,
} from '@/lib/agent-settings'
import { DEFAULT_BASE_URL, DEFAULT_MODEL_NAME, DEFAULT_PROVIDER_ID } from '@/lib/defaults'
import type { LLMConfigData } from './drawer/types'
import { CapabilitySettings } from './CapabilitySettings'
import { ModelCombobox } from './ModelCombobox'
import { PlatformSecuritySettings } from './PlatformSecuritySettings'

export type PlatformGovernanceSection = 'model' | 'network' | 'security'

type ProviderOption = {
  id: string
  name: string
  default_base_url: string
  default_model: string
}

const inputClass =
  'w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'

const FALLBACK_PROVIDERS: ProviderOption[] = [
  { id: DEFAULT_PROVIDER_ID, name: 'DeepSeek', default_model: DEFAULT_MODEL_NAME, default_base_url: DEFAULT_BASE_URL },
  { id: 'custom', name: '自定义 OpenAI 兼容接口', default_model: '', default_base_url: '' },
]

export function PlatformGovernancePanel({
  section,
  onNavigateSection,
}: {
  section: PlatformGovernanceSection
  onNavigateSection?: (next: PlatformGovernanceSection) => void
}) {
  const requests = useRef(new Set<AbortController>())
  const modelsRequest = useRef<AbortController | null>(null)
  const savingRef = useRef(false)

  const [savedModel, setSavedModel] = useState<LLMConfigData | null>(null)
  const [model, setModel] = useState<LLMConfigData | null>(null)
  const [fallbackModelsText, setFallbackModelsText] = useState('')
  const [providerOptions, setProviderOptions] = useState<ProviderOption[]>(FALLBACK_PROVIDERS)
  const [apiKey, setApiKey] = useState('')
  const [catalog, setCatalog] = useState<CapabilityCatalog | null>(null)
  const [draft, setDraft] = useState<CapabilityDraft | null>(null)
  const [loading, setLoading] = useState(true)
  const [forbidden, setForbidden] = useState(false)
  const [reloadSeq, setReloadSeq] = useState(0)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [errorField, setErrorField] = useState('')
  const [conflict, setConflict] = useState(false)
  const [notice, setNotice] = useState('')
  const [confirmReload, setConfirmReload] = useState(false)

  const [availableModels, setAvailableModels] = useState<string[]>([])
  const [fetchingModels, setFetchingModels] = useState(false)
  const [modelNotice, setModelNotice] = useState('')
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<{ ok: boolean; message: string } | null>(null)

  const modelDirty = Boolean(model && savedModel && modelChanged(model, savedModel, apiKey))
  const policyDirty = Boolean(catalog && draft && policyChanged(catalog, draft))
  const deploymentDirty = Boolean(catalog && draft && deploymentChanged(catalog, draft))
  const dirty = modelDirty || policyDirty || deploymentDirty

  useEffect(() => {
    const controller = new AbortController()
    requests.current.add(controller)
    setLoading(true)
    setForbidden(false)
    setError('')
    setNotice('')
    setTestResult(null)
    setConflict(false)
    setErrorField('')
    setAvailableModels([])
    setModelNotice('')

    Promise.all([
      settingsRequest<{ config: LLMConfigData; providers?: ProviderOption[] }>('/api/agent/config', {
        signal: controller.signal,
      }),
      settingsRequest<CapabilityCatalog>('/api/agent/capabilities', { signal: controller.signal }),
    ])
      .then(([config, nextCatalog]) => {
        if (controller.signal.aborted) return
        if (Array.isArray(config.providers) && config.providers.length > 0) {
          setProviderOptions(config.providers)
        }
        setModel(config.config)
        setSavedModel(config.config)
        setFallbackModelsText(
          Array.isArray(config.config.fallback_models) ? config.config.fallback_models.join(', ') : '',
        )
        setApiKey('')
        setCatalog(nextCatalog)
        setDraft(capabilityDraft(nextCatalog))
      })
      .catch((cause) => {
        if (controller.signal.aborted) return
        if (cause instanceof SettingsRequestError && cause.status === 403) {
          setForbidden(true)
        } else {
          setError(`加载配置失败：${cause instanceof Error ? cause.message : '网络异常'}`)
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
        requests.current.delete(controller)
      })

    return () => {
      controller.abort()
    }
  }, [reloadSeq])

  function changed() {
    setNotice('')
    if (!conflict) setError('')
    setErrorField('')
  }

  function changeModel(next: LLMConfigData) {
    changed()
    modelsRequest.current?.abort()
    setFetchingModels(false)
    setAvailableModels([])
    setModelNotice('')
    setTestResult(null)
    setModel(next)
  }

  function performReload() {
    if (savingRef.current) return
    requests.current.forEach((c) => c.abort())
    modelsRequest.current = null
    setFetchingModels(false)
    setTesting(false)
    setReloadSeq((v) => v + 1)
  }

  async function save() {
    if (!model || !savedModel || !catalog || !draft || savingRef.current || !dirty) return
    savingRef.current = true
    setSaving(true)
    setError('')
    setNotice('')
    setErrorField('')
    const controller = new AbortController()
    requests.current.add(controller)
    try {
      await saveSettings({
        model,
        savedModel,
        apiKey,
        catalog,
        draft,
        signal: controller.signal,
        onPolicySaved(next) {
          setCatalog(next)
          setDraft((current) => ({
            ...capabilityDraft(next),
            ...(current
              ? {
                  deploymentPolicy: current.deploymentPolicy,
                  extensionOriginText: current.extensionOriginText,
                  webOriginText: current.webOriginText,
                  allowProxyFakeIp: current.allowProxyFakeIp,
                }
              : {}),
          }))
        },
        onDeploymentSaved(next) {
          setCatalog((current) => (current ? { ...current, deployment_network: next } : current))
          setDraft((current) =>
            current
              ? {
                  ...current,
                  deploymentPolicy: next,
                  extensionOriginText: next.values.extension_private_origins.join('\n'),
                  webOriginText: next.values.web_private_origins.join('\n'),
                  allowProxyFakeIp: Boolean(next.values.allow_proxy_fake_ip),
                }
              : current,
          )
        },
        onModelSaved(next) {
          setModel(next)
          setSavedModel(next)
          setFallbackModelsText(Array.isArray(next.fallback_models) ? next.fallback_models.join(', ') : '')
          setApiKey('')
        },
      })
      if (!controller.signal.aborted) {
        setNotice(
          policyDirty || deploymentDirty
            ? '配置已保存。后续网络请求按最新规则检查，其它能力变更对新任务生效。'
            : '配置已保存。',
        )
      }
    } catch (cause) {
      if (controller.signal.aborted) return
      setError(cause instanceof Error ? cause.message : '保存失败，未完成的更改已保留')
      if (cause instanceof SettingsValidationError) {
        const nextSection: PlatformGovernanceSection =
          cause.page === 'web' ? 'network' : cause.page === 'capabilities' ? 'security' : 'model'
        onNavigateSection?.(nextSection)
        setErrorField(cause.field)
        requestAnimationFrame(() => {
          const el = document.getElementById(cause.field)
          const details = el?.closest('details')
          if (details) details.open = true
          el?.focus()
        })
      } else if (cause instanceof SettingsSaveError) {
        const nextSection: PlatformGovernanceSection =
          cause.page === 'web' ? 'network' : cause.page === 'capabilities' ? 'security' : 'model'
        onNavigateSection?.(nextSection)
        setConflict(cause.conflict)
      }
    } finally {
      savingRef.current = false
      if (!controller.signal.aborted) setSaving(false)
      requests.current.delete(controller)
    }
  }

  async function fetchModels() {
    if (!model || fetchingModels) return
    const controller = new AbortController()
    modelsRequest.current = controller
    requests.current.add(controller)
    setFetchingModels(true)
    setModelNotice('')
    try {
      const data = await settingsRequest<{ models?: string[]; source?: string; message?: string }>('/api/agent/models', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        signal: controller.signal,
        body: JSON.stringify({ provider: model.provider, base_url: model.base_url, api_key: apiKey.trim() || undefined }),
      })
      if (!controller.signal.aborted) {
        const models = [...new Set((data.models || []).filter((name) => typeof name === 'string' && name.trim()))]
        setAvailableModels(models)
        setModelNotice(
          models.length === 0
            ? '未获取到可用模型，可重试或手动输入模型标识。'
            : data.source === 'remote'
              ? ''
              : data.message || '已载入常用预设，也可手动输入模型标识',
        )
      }
    } catch (cause) {
      if (!controller.signal.aborted) {
        setModelNotice(`获取模型失败：${cause instanceof Error ? cause.message : '网络异常'}`)
      }
    } finally {
      if (!controller.signal.aborted) setFetchingModels(false)
      requests.current.delete(controller)
    }
  }

  async function testConnection() {
    if (testing || modelDirty) return
    const controller = new AbortController()
    requests.current.add(controller)
    setTesting(true)
    setTestResult(null)
    try {
      const data = await settingsRequest<{ success: boolean; message?: string; error?: string }>(
        '/api/agent/config/test',
        { method: 'POST', signal: controller.signal },
      )
      if (!controller.signal.aborted) {
        setTestResult({ ok: data.success, message: data.message || data.error || '测试完成' })
      }
    } catch (cause) {
      if (!controller.signal.aborted) {
        setTestResult({ ok: false, message: cause instanceof Error ? cause.message : '测试连接失败' })
      }
    } finally {
      if (!controller.signal.aborted) setTesting(false)
      requests.current.delete(controller)
    }
  }

  if (loading) {
    return (
      <div className="mx-auto max-w-4xl p-6 flex items-center gap-2 text-sm text-slate-500 dark:text-slate-400" role="status">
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
          模型引擎连接、网络安全与代理例外、以及全平台风控策略仅对管理员开放。如需调整联系系统管理员处理。
        </p>
      </div>
    )
  }

  if (!model || !catalog || !draft) {
    return (
      <div className="mx-auto max-w-3xl p-6 space-y-3">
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

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex-1 overflow-y-auto px-6 py-5">
        <div className="mx-auto max-w-3xl space-y-6 rounded-xl border border-slate-200/90 bg-white p-6 dark:border-slate-800 dark:bg-slate-900">
          {section === 'model' && (
            <section aria-label="全局模型引擎配置" className="space-y-5">
              <div>
                <h3 className="text-base font-semibold">默认大模型引擎连接</h3>
                <p className="mt-1 text-sm leading-6 text-slate-500 dark:text-slate-400">
                  服务级默认大模型配置，供所有未单独指定覆盖模型的智能体及后台压缩复用。
                </p>
              </div>
              <fieldset disabled={saving || testing} className="space-y-5">
                <div>
                  <label htmlFor="pg-model-provider" className="mb-2 block text-sm font-medium">
                    模型提供商
                  </label>
                  <select
                    id="pg-model-provider"
                    className={inputClass}
                    value={model.provider}
                    onChange={(event) => {
                      const selected = providerOptions.find((item) => item.id === event.target.value)
                      setApiKey('')
                      if (selected) {
                        changeModel({
                          ...model,
                          provider: selected.id,
                          model_name: selected.default_model,
                          base_url: selected.default_base_url,
                        })
                      } else {
                        changeModel({ ...model, provider: event.target.value })
                      }
                    }}
                  >
                    {providerOptions.map((item) => (
                      <option key={item.id} value={item.id}>
                        {item.name}
                      </option>
                    ))}
                  </select>
                </div>

                <div>
                  <label htmlFor="model-name" className="mb-2 block text-sm font-medium">
                    模型标识
                  </label>
                  <ModelCombobox
                    value={model.model_name}
                    models={availableModels}
                    disabled={saving || testing}
                    invalid={errorField === 'model-name'}
                    inputClassName={inputClass}
                    fetching={fetchingModels}
                    onFetch={fetchModels}
                    onChange={(name) => {
                      changed()
                      setTestResult(null)
                      setModel({ ...model, model_name: name })
                    }}
                  />
                  {modelNotice && (
                    <p role="status" className="mt-2 text-sm leading-6 text-slate-500 dark:text-slate-400">
                      {modelNotice}
                    </p>
                  )}
                </div>

                <div>
                  <label htmlFor="model-url" className="mb-2 block text-sm font-medium">
                    Base URL
                  </label>
                  <input
                    id="model-url"
                    value={model.base_url}
                    maxLength={2048}
                    onChange={(event) => changeModel({ ...model, base_url: event.target.value })}
                    placeholder={DEFAULT_BASE_URL}
                    spellCheck={false}
                    className={`${inputClass} font-mono`}
                  />
                </div>

                <div>
                  <label htmlFor="model-key" className="mb-2 block text-sm font-medium">
                    API Key
                  </label>
                  <input
                    id="model-key"
                    type="password"
                    autoComplete="new-password"
                    maxLength={4096}
                    value={apiKey}
                    onChange={(event) => {
                      changeModel(model)
                      setApiKey(event.target.value)
                    }}
                    placeholder={
                      savedModel?.has_api_key && model.provider === savedModel.provider
                        ? '留空保留已保存的密钥'
                        : '输入密钥（Ollama 通常无需填写）'
                    }
                    className={`${inputClass} font-mono`}
                  />
                  <p className="mt-2 text-sm leading-6 text-slate-500 dark:text-slate-400">
                    {savedModel?.has_api_key && model.provider === savedModel.provider
                      ? `已配置 ${savedModel.api_key_masked || '密钥'}。同一提供商下留空会沿用已有密钥，包括更改 Base URL 后。`
                      : '切换提供商不会沿用原提供商的密钥。'}
                  </p>
                </div>

                <details className="border-t border-slate-200 pt-4 dark:border-slate-800">
                  <summary className="cursor-pointer rounded text-sm font-medium focus-visible:outline-2 focus-visible:outline-blue-500">
                    高级参数
                  </summary>
                  <div className="mt-4 grid grid-cols-1 gap-4 sm:grid-cols-2">
                    {modelLimits.map(([key, label, min, max, step]) => (
                      <div key={key}>
                        <label htmlFor={`model-${key}`} className="mb-2 block text-sm">
                          {label}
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
                          className={inputClass}
                        />
                      </div>
                    ))}
                    <div>
                      <label htmlFor="model-topic_idle_timeout_minutes" className="mb-2 block text-sm">
                        话题静默切段超时（分钟，0 关闭）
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
                        className={inputClass}
                      />
                    </div>
                    <div>
                      <label htmlFor="model-summary-name" className="mb-2 block text-sm">
                        后台压缩模型（可选）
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
                        className={`${inputClass} font-mono`}
                      />
                    </div>
                    <div className="sm:col-span-2">
                      <label htmlFor="model-fallback-models" className="mb-2 block text-sm">
                        备选降级模型（可选，逗号分隔）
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
                        className={`${inputClass} font-mono`}
                      />
                    </div>
                  </div>
                </details>
              </fieldset>

              <div className="border-t border-slate-200 pt-4 dark:border-slate-800">
                <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={testConnection}
                    disabled={testing || saving || modelDirty}
                  >
                    {testing && <Loader2 className="mr-2 h-3.5 w-3.5 animate-spin" />}
                    {testing ? '测试中……' : '测试已保存连接'}
                  </Button>
                  {testResult && (
                    <p
                      role={testResult.ok ? 'status' : 'alert'}
                      className={`text-sm ${
                        testResult.ok ? 'text-emerald-700 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'
                      }`}
                    >
                      {testResult.message}
                    </p>
                  )}
                </div>
                {modelDirty && (
                  <p className="mt-2 text-xs text-slate-500 dark:text-slate-400">先保存模型修改，再测试实际生效的连接。</p>
                )}
              </div>
            </section>
          )}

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

      {/* 底部统一状态与保存条 */}
      <div className="shrink-0 border-t border-slate-200 bg-white px-6 py-3.5 dark:border-slate-800 dark:bg-slate-900">
        <div className="mx-auto flex max-w-3xl flex-wrap items-center justify-between gap-3">
          <div aria-live="polite" className="min-w-0 flex-1 text-sm">
            {saving ? (
              <span className="inline-flex items-center gap-2 text-slate-500 dark:text-slate-400">
                <Loader2 className="h-4 w-4 animate-spin" />
                正在保存全局配置……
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
            ) : dirty ? (
              <span className="text-slate-500 dark:text-slate-400">有未保存的全局配置更改</span>
            ) : (
              <span className="text-xs text-slate-400 dark:text-slate-500">当前设置已与服务端同步</span>
            )}
          </div>
          <div className="ml-auto flex items-center gap-2">
            {(dirty || conflict || error) && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={saving}
                onClick={() => (dirty ? setConfirmReload(true) : performReload())}
              >
                <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
                重新载入
              </Button>
            )}
            <Button
              type="button"
              size="sm"
              disabled={saving || testing || !dirty || conflict}
              onClick={() => void save()}
            >
              {saving && <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />}
              {saving ? '保存中……' : '保存更改'}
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
