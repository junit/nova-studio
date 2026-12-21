import { useEffect, useRef, useState } from 'react'
import {
  capabilityDraft,
  deploymentChanged,
  modelChanged,
  policyChanged,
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
    setModel(null)
    setSavedModel(null)
    setFallbackModelsText('')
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

  function performReload() {
    if (savingRef.current) return
    abortAll()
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
          onModelSavedRef.current?.(next)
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
    modelDirty,
    policyDirty,
    deploymentDirty,
    dirty,
    abortAll,
    changed,
    changeModel,
    performReload,
    save,
    fetchModels,
    testConnection,
  }
}
