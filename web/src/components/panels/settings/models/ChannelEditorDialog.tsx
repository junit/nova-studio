import React, { useEffect, useState } from 'react'
import { Activity, CheckCircle2, Eye, EyeOff, Loader2, X, XCircle } from 'lucide-react'
import { Button } from '@/components/ui/button'
import type { ApiProtocol } from '@/components/panels/agent/drawer/types'
import {
  createModelChannel,
  testModelChannel,
  updateModelChannel,
  type ModelChannelItem,
  type ModelRegistrySnapshot,
  type ProviderPresetItem,
} from '@/lib/model-registry'

const INPUT_CLASS =
  'h-9 w-full rounded-xl border border-slate-200 bg-white px-3 text-xs text-slate-900 placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/20 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'

interface Props {
  open: boolean
  editingChannel: ModelChannelItem | null
  presets: ProviderPresetItem[]
  existingChannelIds: string[]
  initialPresetId?: string
  onClose: () => void
  onSaved: (registry: ModelRegistrySnapshot, channelId: string) => void
  onOpenNetworkSettings?: () => void
}

function isLoopbackUrl(raw: string): boolean {
  const val = raw.trim()
  if (!val) return false
  try {
    const h = new URL(val).hostname.toLowerCase()
    return h === 'localhost' || h === '127.0.0.1' || h === '::1' || h === '[::1]'
  } catch {
    return /(?:localhost|127\.0\.0\.1)/i.test(val)
  }
}

export const ChannelEditorDialog: React.FC<Props> = ({
  open,
  editingChannel,
  presets,
  existingChannelIds,
  initialPresetId,
  onClose,
  onSaved,
  onOpenNetworkSettings,
}) => {
  const [providerType, setProviderType] = useState('custom')
  const [name, setName] = useState('')
  const [baseUrl, setBaseUrl] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [clearApiKey, setClearApiKey] = useState(false)
  const [showKey, setShowKey] = useState(false)
  const [apiProtocol, setApiProtocol] = useState<ApiProtocol>('auto')
  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  const [error, setError] = useState('')
  const [testResult, setTestResult] = useState<{ ok: boolean; text: string } | null>(null)

  useEffect(() => {
    if (!open) return
    setError('')
    setTestResult(null)
    setShowKey(false)
    setApiKey('')
    setClearApiKey(false)
    if (editingChannel) {
      setProviderType(editingChannel.provider_type || 'custom')
      setName(editingChannel.name)
      setBaseUrl(editingChannel.base_url || '')
      setApiProtocol(editingChannel.api_protocol || 'auto')
    } else {
      const preset = initialPresetId
        ? presets.find((p) => p.id === initialPresetId)
        : presets.find((p) => p.id === 'custom')
      const nextType = preset?.id || 'custom'
      setProviderType(nextType)
      setName(nextType === 'custom' ? '' : preset?.name || '')
      setBaseUrl(preset?.default_base_url || '')
      setApiProtocol('auto')
    }
  }, [open, editingChannel, initialPresetId, presets])

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !saving) onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, saving, onClose])

  if (!open) return null

  const isLocal = isLoopbackUrl(baseUrl)
  const isBuiltinEdit = Boolean(editingChannel?.is_builtin)

  const handlePresetChange = (nextType: string) => {
    setProviderType(nextType)
    setTestResult(null)
    if (!editingChannel) {
      const preset = presets.find((p) => p.id === nextType)
      if (preset) {
        setName(nextType === 'custom' ? '' : preset.name)
        setBaseUrl(preset.default_base_url || '')
      }
    }
  }

  const handleSave = async () => {
    const cleanName = name.trim()
    if (!cleanName) {
      setError('请填写渠道名称')
      return
    }
    setSaving(true)
    setError('')
    try {
      if (editingChannel) {
        const res = await updateModelChannel(editingChannel.id, {
          name: cleanName,
          provider_type: providerType,
          base_url: baseUrl.trim(),
          api_key: apiKey.trim() ? apiKey.trim() : undefined,
          clear_api_key: clearApiKey,
          api_protocol: apiProtocol,
        })
        onSaved(res.registry, res.channel_id)
      } else {
        const useBuiltinId =
          providerType !== 'custom' &&
          !existingChannelIds.includes(providerType) &&
          presets.some((p) => p.id === providerType)
        const res = await createModelChannel({
          id: useBuiltinId ? providerType : undefined,
          name: cleanName,
          provider_type: providerType,
          base_url: baseUrl.trim(),
          api_key: apiKey.trim() || undefined,
          api_protocol: apiProtocol,
        })
        onSaved(res.registry, res.channel_id)
      }
      onClose()
    } catch (e: any) {
      setError(e?.message || '保存渠道失败')
    } finally {
      setSaving(false)
    }
  }

  const handleTest = async () => {
    if (!editingChannel) return
    setTesting(true)
    setTestResult(null)
    try {
      const res = await testModelChannel(editingChannel.id)
      setTestResult({
        ok: Boolean(res.success),
        text: res.success ? res.message || '连接成功' : res.error || '连接失败',
      })
    } catch (e: any) {
      setTestResult({ ok: false, text: e?.message || '测试请求失败' })
    } finally {
      setTesting(false)
    }
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={editingChannel ? '编辑模型渠道' : '新增模型渠道'}
      onClick={() => !saving && onClose()}
      className="fixed inset-0 z-[70] flex items-center justify-center bg-slate-950/40 p-4 backdrop-blur-[1px]"
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="w-full max-w-lg rounded-2xl border border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="flex items-start justify-between gap-3 border-b border-slate-100 p-4 dark:border-slate-800">
          <div>
            <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
              {editingChannel ? `编辑渠道 · ${editingChannel.name}` : '新增模型渠道 / 网关'}
            </h3>
            <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
              渠道凭证被该渠道下所有模型共享，修改密钥一次即可全渠道生效。
            </p>
          </div>
          <button
            type="button"
            disabled={saving}
            onClick={onClose}
            aria-label="关闭"
            className="cursor-pointer rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="space-y-3.5 p-4 text-xs">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label className="mb-1 block font-medium text-slate-700 dark:text-slate-300">厂商 / 网关类型</label>
              <select
                value={providerType}
                disabled={isBuiltinEdit || saving}
                onChange={(e) => handlePresetChange(e.target.value)}
                className={INPUT_CLASS}
              >
                {presets.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.name}
                  </option>
                ))}
                {!presets.some((p) => p.id === providerType) && (
                  <option value={providerType}>{providerType}</option>
                )}
              </select>
            </div>
            <div>
              <label className="mb-1 block font-medium text-slate-700 dark:text-slate-300">渠道名称 *</label>
              <input
                type="text"
                value={name}
                disabled={saving}
                maxLength={128}
                placeholder="如 本地聚合网关 3425"
                onChange={(e) => setName(e.target.value)}
                className={INPUT_CLASS}
              />
            </div>
          </div>

          <div>
            <label className="mb-1 block font-medium text-slate-700 dark:text-slate-300">Base URL</label>
            <input
              type="text"
              value={baseUrl}
              disabled={saving}
              maxLength={2048}
              spellCheck={false}
              placeholder="如 http://127.0.0.1:3425 或 https://api.openai.com/v1"
              onChange={(e) => {
                setBaseUrl(e.target.value)
                setTestResult(null)
              }}
              className={`${INPUT_CLASS} font-mono`}
            />
          </div>

          {isLocal && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-blue-100 bg-blue-50/60 px-3 py-2 text-[11px] text-blue-800 dark:border-blue-900/50 dark:bg-blue-950/25 dark:text-blue-300">
              <span>检测到本地地址：生产环境若被端口白名单拦截，可在「网络访问」追加端口。</span>
              {onOpenNetworkSettings && (
                <button
                  type="button"
                  onClick={() => {
                    onClose()
                    onOpenNetworkSettings()
                  }}
                  className="shrink-0 cursor-pointer font-medium underline underline-offset-2"
                >
                  前往网络访问 →
                </button>
              )}
            </div>
          )}

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <div className="mb-1 flex items-center justify-between gap-2">
                <label className="font-medium text-slate-700 dark:text-slate-300">API Key</label>
                {editingChannel?.has_api_key && !clearApiKey && (
                  <button
                    type="button"
                    onClick={() => {
                      setClearApiKey(true)
                      setApiKey('')
                    }}
                    className="cursor-pointer text-[10px] text-rose-500 hover:underline"
                  >
                    清空密钥
                  </button>
                )}
              </div>
              <div className="relative">
                <input
                  type={showKey ? 'text' : 'password'}
                  autoComplete="new-password"
                  value={apiKey}
                  disabled={saving || clearApiKey}
                  maxLength={4096}
                  placeholder={
                    clearApiKey
                      ? '保存后将清空已存密钥'
                      : editingChannel?.has_api_key
                      ? `留空保留 (${editingChannel.api_key_masked})`
                      : isLocal || providerType === 'ollama'
                      ? '本地服务通常免填'
                      : '输入 API Key'
                  }
                  onChange={(e) => setApiKey(e.target.value)}
                  className={`${INPUT_CLASS} pr-9 font-mono`}
                />
                <button
                  type="button"
                  aria-label={showKey ? '隐藏密钥' : '显示密钥'}
                  onClick={() => setShowKey((prev) => !prev)}
                  className="absolute inset-y-0 right-0 flex w-9 cursor-pointer items-center justify-center text-slate-400 hover:text-slate-700 dark:hover:text-slate-200"
                >
                  {showKey ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                </button>
              </div>
            </div>

            <div>
              <label className="mb-1 block font-medium text-slate-700 dark:text-slate-300">默认接口协议</label>
              <select
                value={apiProtocol}
                disabled={saving}
                onChange={(e) => setApiProtocol(e.target.value as ApiProtocol)}
                className={INPUT_CLASS}
              >
                <option value="auto">自动识别（推荐）</option>
                <option value="openai-completions">OpenAI Completions</option>
                <option value="openai-responses">OpenAI Responses</option>
                <option value="anthropic-messages">Anthropic Messages</option>
                <option value="google-generative-ai">Google Gemini</option>
              </select>
            </div>
          </div>

          {error && (
            <div role="alert" className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-[11px] text-rose-700 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-300">
              {error}
            </div>
          )}

          {testResult && (
            <div
              className={`flex items-center gap-1.5 rounded-lg border px-3 py-2 text-[11px] ${
                testResult.ok
                  ? 'border-emerald-200 bg-emerald-50 text-emerald-800 dark:border-emerald-900/60 dark:bg-emerald-950/30 dark:text-emerald-300'
                  : 'border-rose-200 bg-rose-50 text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-300'
              }`}
            >
              {testResult.ok ? <CheckCircle2 className="h-3.5 w-3.5 shrink-0" /> : <XCircle className="h-3.5 w-3.5 shrink-0" />}
              <span className="break-all">{testResult.text}</span>
            </div>
          )}
        </div>

        <div className="flex items-center justify-between gap-2 border-t border-slate-100 p-3.5 dark:border-slate-800">
          <div>
            {editingChannel && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={testing || saving || !baseUrl.trim()}
                onClick={() => void handleTest()}
                className="h-8 gap-1.5 text-xs cursor-pointer"
              >
                {testing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Activity className="h-3.5 w-3.5" />}
                <span>测试连通</span>
              </Button>
            )}
          </div>
          <div className="flex items-center gap-2">
            <Button type="button" variant="outline" size="sm" disabled={saving} onClick={onClose} className="h-8 text-xs cursor-pointer">
              取消
            </Button>
            <Button type="button" size="sm" disabled={saving} onClick={() => void handleSave()} className="h-8 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer">
              {saving ? '保存中…' : editingChannel ? '保存渠道' : '添加渠道'}
            </Button>
          </div>
        </div>
      </div>
    </div>
  )
}
