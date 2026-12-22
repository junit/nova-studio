import { useEffect, useMemo, useRef, useState } from 'react'
import {
  capabilityDraft,
  deploymentChanged,
  modelChanged,
  policyChanged,
  providerProfileChanged,
  saveSettings,
  SettingsRequestError,
  settingsRequest,
  SettingsSaveError,
  SettingsValidationError,
  type CapabilityCatalog,
  type CapabilityDraft,
  type SettingsPage,
} from '@/lib/agent-settings'
import { DEFAULT_BASE_URL, DEFAULT_MODEL_NAME, DEFAULT_PROVIDER_ID } from '@/lib/defaults'
import type { LLMConfigData } from '@/components/panels/agent/drawer/types'

export type ProviderOption = {
  id: string
  name: string
  default_base_url: string
  default_model: string
  models?: string[]
}

type ProviderDraftEntry = {
  model_name: string
  base_url: string
  apiKey: string
  summary_model_name: string
  fallback_models: string[]
  fallbackModelsText: string
}

export const GOVERNANCE_INPUT_CLASS =
  'w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'

export const FALLBACK_GOVERNANCE_PROVIDERS: ProviderOption[] = [
  { id: DEFAULT_PROVIDER_ID, name: 'DeepSeek', default_model: DEFAULT_MODEL_NAME, default_base_url: DEFAULT_BASE_URL },
  { id: 'custom', name: '自定义 OpenAI 兼容接口', default_model: '', default_base_url: '' },
]

export interface UsePlatformGovernanceFormOptions {
  onModelSaved?: (model: LLMConfigData) => void
  onValidationError?: (page: SettingsPage, field: string) => void
  onSaveError?: (page: SettingsPage, conflict: boolean) => void
}

function hydrateProviderFields(
  providerId: string,
  savedModel: LLMConfigData,
  providers: ProviderOption[],
): Omit<ProviderDraftEntry, 'apiKey'> {
  const savedProfile = savedModel.provider_profiles?.[providerId]
  if (savedProfile) {
    const fallbacks = Array.isArray(savedProfile.fallback_models) ? savedProfile.fallback_models : []
    return {
      model_name: savedProfile.model_name || '',
      base_url: savedProfile.base_url || '',
      summary_model_name: savedProfile.summary_model_name || '',
      fallback_models: fallbacks,
      fallbackModelsText: fallbacks.join(', '),
    }
  }
  if (providerId === savedModel.provider) {
    const fallbacks = Array.isArray(savedModel.fallback_models) ? savedModel.fallback_models : []
    return {
      model_name: savedModel.model_name || '',
      base_url: savedModel.base_url || '',
      summary_model_name: savedModel.summary_model_name || '',
      fallback_models: fallbacks,
      fallbackModelsText: fallbacks.join(', '),
    }
  }
  const tpl = providers.find((item) => item.id === providerId)
  return {
    model_name: tpl?.default_model || '',
    base_url: tpl?.default_base_url || '',
    summary_model_name: '',
    fallback_models: [],
    fallbackModelsText: '',
  }
}

export function usePlatformGovernanceForm(options: UsePlatformGovernanceFormOptions = {}) {
  const { onModelSaved, onValidationError, onSaveError } = options
  const requests = useRef(new Set<AbortController>())
  const modelsRequest = useRef<AbortController | null>(null)
  const savingRef = useRef(false)
  const onValidationErrorRef = useRef(onValidationError)
  const onSaveErrorRef = useRef(onSaveError)
  const onModelSavedRef = useRef(onModelSaved)
  onValidationErrorRef.current = onValidationError
  onSaveErrorRef.current = onSaveError
  onModelSavedRef.current = onModelSaved

  const [savedModel, setSavedModel] = useState<LLMConfigData | null>(null)
  const [model, setModel] = useState<LLMConfigData | null>(null)
  const [fallbackModelsText, setFallbackModelsText] = useState('')
  const [providerOptions, setProviderOptions] = useState<ProviderOption[]>(FALLBACK_GOVERNANCE_PROVIDERS)
  const [providerDrafts, setProviderDrafts] = useState<Record<string, ProviderDraftEntry>>({})
  const [apiKey, setApiKey] = useState('')
  const [catalog, setCatalog] = useState<CapabilityCatalog | null>(null)
  const [draft, setDraft] = useState<CapabilityDraft | null>(null)
  const [loading, setLoading] = useState(true)
  const [forbidden, setForbidden] = useState(false)
  const [reloadSeq, setReloadSeq] = useState(0)
  const [saving, setSaving] = useState(false)
  const [activating, setActivating] = useState(false)
  const [error, setError] = useState('')
  const [errorField, setErrorField] = useState('')
  const [conflict, setConflict] = useState(false)
  const [notice, setNotice] = useState('')

  const [availableModels, setAvailableModels] = useState<string[]>([])
  const [fetchingModels, setFetchingModels] = useState(false)
  const [modelNotice, setModelNotice] = useState('')
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<{ ok: boolean; message: string } | null>(null)

  const currentProviderOption = useMemo(
    () => providerOptions.find((item) => item.id === model?.provider),
    [providerOptions, model?.provider],
  )
  const isViewingActiveProvider = Boolean(model && savedModel && model.provider === savedModel.provider)
  const modelDirty = Boolean(model && savedModel && modelChanged(model, savedModel, apiKey))
  const viewedProviderDirty = Boolean(
    model &&
      savedModel &&
      providerProfileChanged(
        model,
        savedModel,
        apiKey,
        currentProviderOption
          ? { model_name: currentProviderOption.default_model, base_url: currentProviderOption.default_base_url }
          : undefined,
      ),
  )
  const policyDirty = Boolean(catalog && draft && policyChanged(catalog, draft))
  const deploymentDirty = Boolean(catalog && draft && deploymentChanged(catalog, draft))
  const dirty = modelDirty || policyDirty || deploymentDirty

  const dirtyProviderIds = useMemo(() => {
    const ids = new Set<string>()
    if (!savedModel) return ids
    if (model && viewedProviderDirty) ids.add(model.provider)
    for (const [providerId, entry] of Object.entries(providerDrafts)) {
      if (model && providerId === model.provider) continue
      const tpl = providerOptions.find((item) => item.id === providerId)
      const tempConfig: LLMConfigData = {
        ...savedModel,
        provider: providerId,
        model_name: entry.model_name,
        base_url: entry.base_url,
        summary_model_name: entry.summary_model_name,
        fallback_models: entry.fallback_models,
      }
      if (
        providerProfileChanged(
          tempConfig,
          savedModel,
          entry.apiKey,
          tpl ? { model_name: tpl.default_model, base_url: tpl.default_base_url } : undefined,
        )
      ) {
        ids.add(providerId)
      }
    }
    return ids
  }, [savedModel, model, viewedProviderDirty, providerDrafts, providerOptions])

  useEffect(() => {
    const controller = new AbortController()
    requests.current.add(controller)
    setLoading(true)
    setForbidden(false)
    setError('')
    setNotice('')
    setTestResult(null)
    setConflict(false)
    setModel(null)
    setSavedModel(null)
    setFallbackModelsText('')
    setProviderDrafts({})
    setCatalog(null)
    setDraft(null)
    setApiKey('')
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

  function abortAll() {
    requests.current.forEach((controller) => controller.abort())
    modelsRequest.current = null
  }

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

  /** 在左侧切换正在查看/编辑的厂商：保留各厂商草稿，不会修改全局默认或丢失已保存密钥。 */
  function selectProvider(providerId: string) {
    if (!model || !savedModel || providerId === model.provider) return
    changed()
    modelsRequest.current?.abort()
    setFetchingModels(false)
    setAvailableModels([])
    setModelNotice('')
    setTestResult(null)

    const currentEntry: ProviderDraftEntry = {
      model_name: model.model_name,
      base_url: model.base_url,
      apiKey,
      summary_model_name: model.summary_model_name || '',
      fallback_models: Array.isArray(model.fallback_models) ? model.fallback_models : [],
      fallbackModelsText,
    }
    const nextDrafts = { ...providerDrafts, [model.provider]: currentEntry }
    setProviderDrafts(nextDrafts)

    const cached = nextDrafts[providerId]
    const nextFields = cached || {
      ...hydrateProviderFields(providerId, savedModel, providerOptions),
      apiKey: '',
    }
    setApiKey(nextFields.apiKey)
    setFallbackModelsText(nextFields.fallbackModelsText)
    setModel({
      ...model,
      provider: providerId,
      model_name: nextFields.model_name,
      base_url: nextFields.base_url,
      summary_model_name: nextFields.summary_model_name,
      fallback_models: nextFields.fallback_models,
    })
  }

  function performReload() {
    if (savingRef.current) return
    abortAll()
    setFetchingModels(false)
    setTesting(false)
    setReloadSeq((v) => v + 1)
  }

  async function save(saveOptions?: { activate?: boolean; forceModelWrite?: boolean; customNotice?: string }) {
    if (!model || !savedModel || !catalog || !draft || savingRef.current) return
    const activate = saveOptions?.activate ?? true
    const forceModelWrite = Boolean(saveOptions?.forceModelWrite)
    const shouldWriteModel = forceModelWrite || (activate ? modelDirty : viewedProviderDirty)
    if (!shouldWriteModel && !policyDirty && !deploymentDirty) return

    const viewedProviderId = model.provider
    savingRef.current = true
    setSaving(true)
    if (activate && forceModelWrite) setActivating(true)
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
        activate,
        forceModelWrite: shouldWriteModel && !activate ? true : forceModelWrite,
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
                  localModelAllowedPorts: current.localModelAllowedPorts,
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
                  localModelAllowedPorts: next.values.local_model_allowed_ports || '',
                }
              : current,
          )
        },
        onModelSaved(next) {
          setSavedModel(next)
          setApiKey('')
          setProviderDrafts((prev) => {
            if (!prev[viewedProviderId]) return prev
            const copy = { ...prev }
            delete copy[viewedProviderId]
            return copy
          })
          if (!activate && viewedProviderId !== next.provider) {
            // 仅保存备用厂商档案时，保持界面停留在当前正在编辑的厂商
            const refreshed = hydrateProviderFields(viewedProviderId, next, providerOptions)
            setModel({
              ...next,
              provider: viewedProviderId,
              model_name: refreshed.model_name,
              base_url: refreshed.base_url,
              summary_model_name: refreshed.summary_model_name,
              fallback_models: refreshed.fallback_models,
            })
            setFallbackModelsText(refreshed.fallbackModelsText)
          } else {
            setModel(next)
            setFallbackModelsText(Array.isArray(next.fallback_models) ? next.fallback_models.join(', ') : '')
            onModelSavedRef.current?.(next)
          }
        },
      })
      if (!controller.signal.aborted) {
        if (saveOptions?.customNotice) {
          setNotice(saveOptions.customNotice)
        } else if (!activate && viewedProviderId !== savedModel.provider) {
          const providerName = providerOptions.find((p) => p.id === viewedProviderId)?.name || viewedProviderId
          setNotice(`已保存「${providerName}」档案，全局默认模型保持不变。`)
        } else {
          setNotice(
            policyDirty || deploymentDirty
              ? '配置已保存。后续网络请求按最新规则检查，其它能力变更对新任务生效。'
              : '配置已保存。',
          )
        }
      }
    } catch (cause) {
      if (controller.signal.aborted) return
      setError(cause instanceof Error ? cause.message : '保存失败，未完成的更改已保留')
      if (cause instanceof SettingsValidationError) {
        onValidationErrorRef.current?.(cause.page, cause.field)
        setErrorField(cause.field)
        requestAnimationFrame(() => {
          const el = document.getElementById(cause.field)
          const details = el?.closest('details')
          if (details) details.open = true
          el?.focus()
        })
      } else if (cause instanceof SettingsSaveError) {
        onSaveErrorRef.current?.(cause.page, cause.conflict)
        setConflict(cause.conflict)
      }
    } finally {
      savingRef.current = false
      if (!controller.signal.aborted) {
        setSaving(false)
        setActivating(false)
      }
      requests.current.delete(controller)
    }
  }

  async function activateViewedProvider() {
    if (!model || !savedModel) return
    const providerName = providerOptions.find((p) => p.id === model.provider)?.name || model.provider
    await save({
      activate: true,
      forceModelWrite: true,
      customNotice: `已将全局默认切换为「${providerName} · ${model.model_name.trim()}」。`,
    })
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

  async function testConnection(options?: { live?: boolean }) {
    const live = Boolean(options?.live)
    if (testing || (!live && modelDirty)) return
    const controller = new AbortController()
    requests.current.add(controller)
    setTesting(true)
    setTestResult(null)
    try {
      const init: RequestInit = live && model
        ? {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            signal: controller.signal,
            body: JSON.stringify({
              provider: model.provider,
              model_name: model.model_name.trim(),
              base_url: model.base_url.trim(),
              api_key: apiKey.trim() || undefined,
            }),
          }
        : { method: 'POST', signal: controller.signal }
      const data = await settingsRequest<{ success: boolean; message?: string; error?: string }>(
        '/api/agent/config/test',
        init,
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

  return {
    requests,
    savingRef,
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
    modelDirty,
    viewedProviderDirty,
    dirtyProviderIds,
    policyDirty,
    deploymentDirty,
    dirty,
    abortAll,
    changed,
    changeModel,
    selectProvider,
    performReload,
    save,
    activateViewedProvider,
    fetchModels,
    testConnection,
  }
}
