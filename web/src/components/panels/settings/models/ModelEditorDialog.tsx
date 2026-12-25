import React, { useEffect, useMemo, useState } from 'react'
import {
  Activity,
  Brain,
  Check,
  CheckCircle2,
  Eye,
  Loader2,
  RefreshCw,
  Search,
  Sparkles,
  X,
  XCircle,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { SegmentedControl } from '@/components/ui/segmented-control'
import { Switch } from '@/components/ui/switch'
import type { ApiProtocol } from '@/components/panels/agent/drawer/types'
import {
  batchCreateRegisteredModels,
  createRegisteredModel,
  discoverChannelModels,
  MODEL_KIND_LABELS,
  testRegisteredModel,
  updateRegisteredModel,
  type DiscoveredModelCandidate,
  type ModelChannelItem,
  type ModelKind,
  type ModelRegistrySnapshot,
  type RegisteredModelItem,
} from '@/lib/model-registry'

const INPUT_CLASS =
  'h-9 w-full rounded-xl border border-slate-200 bg-white px-3 text-xs text-slate-900 placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/20 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'

interface Props {
  open: boolean
  editingModel: RegisteredModelItem | null
  channels: ModelChannelItem[]
  initialChannelId?: string
  initialMode?: 'batch' | 'manual'
  onClose: () => void
  onSaved: (registry: ModelRegistrySnapshot, summaryMessage: string) => void
  onRequestAddChannel?: () => void
}

interface BatchSelectionState {
  selected: boolean
  kind: ModelKind
}

export const ModelEditorDialog: React.FC<Props> = ({
  open,
  editingModel,
  channels,
  initialChannelId,
  initialMode = 'batch',
  onClose,
  onSaved,
  onRequestAddChannel,
}) => {
  const [mode, setMode] = useState<'batch' | 'manual'>('batch')
  const [channelId, setChannelId] = useState('')
  const [modelName, setModelName] = useState('')
  const [displayName, setDisplayName] = useState('')
  const [kind, setKind] = useState<ModelKind>('chat')
  const [enabled, setEnabled] = useState(true)
  const [contextWindow, setContextWindow] = useState('')
  const [supportsVision, setSupportsVision] = useState(false)
  const [supportsReasoning, setSupportsReasoning] = useState(false)
  const [apiProtocol, setApiProtocol] = useState<'' | ApiProtocol>('')
  const [description, setDescription] = useState('')

  // Batch discovery state
  const [discovering, setDiscovering] = useState(false)
  const [discoverMessage, setDiscoverMessage] = useState('')
  const [discoverQuery, setDiscoverQuery] = useState('')
  const [discoverKindFilter, setDiscoverKindFilter] = useState<'all' | ModelKind>('all')
  const [candidates, setCandidates] = useState<DiscoveredModelCandidate[]>([])
  const [selections, setSelections] = useState<Record<string, BatchSelectionState>>({})

  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  const [error, setError] = useState('')
  const [testResult, setTestResult] = useState<{ ok: boolean; text: string } | null>(null)

  useEffect(() => {
    if (!open) return
    setError('')
    setTestResult(null)
    setDiscoverMessage('')
    setDiscoverQuery('')
    setDiscoverKindFilter('all')
    setCandidates([])
    setSelections({})

    if (editingModel) {
      setMode('manual')
      setChannelId(editingModel.channel_id)
      setModelName(editingModel.model_name)
      setDisplayName(editingModel.display_name || '')
      setKind(editingModel.kind)
      setEnabled(Boolean(editingModel.enabled))
      setContextWindow(editingModel.context_window ? String(editingModel.context_window) : '')
      setSupportsVision(Boolean(editingModel.supports_vision))
      setSupportsReasoning(Boolean(editingModel.supports_reasoning))
      setApiProtocol(editingModel.api_protocol || '')
      setDescription(editingModel.description || '')
    } else {
      const nextCh =
        (initialChannelId && channels.some((c) => c.id === initialChannelId) ? initialChannelId : '') ||
        channels[0]?.id ||
        ''
      setMode(initialMode)
      setChannelId(nextCh)
      setModelName('')
      setDisplayName('')
      setKind('chat')
      setEnabled(true)
      setContextWindow('')
      setSupportsVision(false)
      setSupportsReasoning(false)
      setApiProtocol('')
      setDescription('')
    }
  }, [open, editingModel, initialChannelId, initialMode, channels])

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !saving) onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, saving, onClose])

  const filteredCandidates = useMemo(() => {
    const q = discoverQuery.trim().toLowerCase()
    return candidates.filter((item) => {
      const effectiveKind = selections[item.model_name]?.kind || item.kind
      if (discoverKindFilter !== 'all' && effectiveKind !== discoverKindFilter) return false
      if (!q) return true
      return item.model_name.toLowerCase().includes(q)
    })
  }, [candidates, discoverQuery, discoverKindFilter, selections])

  const selectedBatchItems = useMemo(() => {
    return candidates.filter((item) => !item.already_registered && selections[item.model_name]?.selected)
  }, [candidates, selections])

  if (!open) return null

  const runDiscover = async (targetChannelId: string) => {
    if (!targetChannelId) return
    setDiscovering(true)
    setError('')
    setDiscoverMessage('')
    try {
      const res = await discoverChannelModels(targetChannelId)
      const list = Array.isArray(res.models) ? res.models : []
      setCandidates(list)
      const nextSel: Record<string, BatchSelectionState> = {}
      for (const item of list) {
        nextSel[item.model_name] = { selected: false, kind: item.kind }
      }
      setSelections(nextSel)
      setDiscoverMessage(res.message || `发现 ${list.length} 个模型`)
    } catch (e: any) {
      setDiscoverMessage('')
      setError(e?.message || '拉取远程模型失败')
    } finally {
      setDiscovering(false)
    }
  }

  const toggleCandidate = (name: string) => {
    setSelections((prev) => ({
      ...prev,
      [name]: {
        kind: prev[name]?.kind || 'chat',
        selected: !prev[name]?.selected,
      },
    }))
  }

  const setCandidateKind = (name: string, nextKind: ModelKind) => {
    setSelections((prev) => ({
      ...prev,
      [name]: {
        selected: prev[name]?.selected ?? true,
        kind: nextKind,
      },
    }))
  }

  const toggleSelectAllVisible = () => {
    const selectable = filteredCandidates.filter((c) => !c.already_registered)
    if (selectable.length === 0) return
    const allSelected = selectable.every((c) => selections[c.model_name]?.selected)
    setSelections((prev) => {
      const next = { ...prev }
      for (const item of selectable) {
        next[item.model_name] = {
          kind: next[item.model_name]?.kind || item.kind,
          selected: !allSelected,
        }
      }
      return next
    })
  }

  const handleSaveBatch = async () => {
    if (!channelId) {
      setError('请先选择所属渠道')
      return
    }
    if (selectedBatchItems.length === 0) {
      setError('请至少勾选一个要导入的模型')
      return
    }
    setSaving(true)
    setError('')
    try {
      const res = await batchCreateRegisteredModels({
        channel_id: channelId,
        items: selectedBatchItems.map((item) => {
          const pickedKind = selections[item.model_name]?.kind || item.kind
          return {
            model_name: item.model_name,
            kind: pickedKind,
            context_window: item.context_window,
            supports_vision: pickedKind === 'vision' ? true : item.supports_vision,
            supports_reasoning: pickedKind === 'chat' ? item.supports_reasoning : false,
          }
        }),
      })
      onSaved(
        res.registry,
        `已导入 ${res.created} 个模型${res.skipped > 0 ? `（跳过 ${res.skipped} 个重复项）` : ''}`,
      )
      onClose()
    } catch (e: any) {
      setError(e?.message || '批量导入失败')
    } finally {
      setSaving(false)
    }
  }

  const handleSaveManual = async () => {
    if (!channelId) {
      setError('请先选择所属渠道')
      return
    }
    const cleanName = modelName.trim()
    if (!cleanName) {
      setError('请填写模型标识（上游真实 Model ID）')
      return
    }
    const parsedCtx = contextWindow.trim() ? Number(contextWindow.trim()) : null
    if (parsedCtx !== null && (!Number.isFinite(parsedCtx) || parsedCtx < 0)) {
      setError('上下文窗口必须为非负整数')
      return
    }
    setSaving(true)
    setError('')
    try {
      const payload = {
        channel_id: channelId,
        model_name: cleanName,
        display_name: displayName.trim(),
        kind,
        enabled,
        context_window: parsedCtx ? Math.round(parsedCtx) : null,
        supports_vision: kind === 'vision' ? true : supportsVision,
        supports_reasoning: kind === 'chat' ? supportsReasoning : false,
        api_protocol: apiProtocol,
        description: description.trim(),
      }
      if (editingModel) {
        const res = await updateRegisteredModel(editingModel.id, payload)
        onSaved(res.registry, `已更新模型「${displayName.trim() || cleanName}」`)
      } else {
        const res = await createRegisteredModel(payload)
        onSaved(res.registry, `已添加模型「${displayName.trim() || cleanName}」`)
      }
      onClose()
    } catch (e: any) {
      setError(e?.message || '保存模型失败')
    } finally {
      setSaving(false)
    }
  }

  const handleTest = async () => {
    if (!editingModel) return
    setTesting(true)
    setTestResult(null)
    try {
      const res = await testRegisteredModel(editingModel.id)
      setTestResult({
        ok: Boolean(res.success),
        text: res.success ? res.message || '连通成功' : res.error || '连通失败',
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
      aria-label={editingModel ? '编辑模型' : '添加模型'}
      onClick={() => !saving && onClose()}
      className="fixed inset-0 z-[70] flex items-center justify-center bg-slate-950/40 p-4 backdrop-blur-[1px]"
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="flex max-h-[88vh] w-full max-w-2xl flex-col rounded-2xl border border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="flex items-start justify-between gap-3 border-b border-slate-100 p-4 dark:border-slate-800">
          <div>
            <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
              {editingModel ? `编辑模型 · ${editingModel.display_name || editingModel.model_name}` : '添加模型到模型库'}
            </h3>
            <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
              {editingModel
                ? '修改别名、类型或能力标记；连接地址与密钥自动继承所属渠道。'
                : '支持从任意已配渠道一键拉取并多选批量导入，或手动录入单个模型。'}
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

        <div className="flex-1 space-y-4 overflow-y-auto p-4 text-xs">
          {!editingModel && (
            <SegmentedControl
              ariaLabel="添加方式"
              size="sm"
              fullWidth
              value={mode}
              onChange={(val) => {
                setMode(val as 'batch' | 'manual')
                setError('')
              }}
              options={[
                { value: 'batch', label: '从渠道拉取并批量导入' },
                { value: 'manual', label: '手动添加单个模型' },
              ]}
            />
          )}

          {/* Channel selector */}
          <div>
            <div className="mb-1 flex items-center justify-between gap-2">
              <label className="font-medium text-slate-700 dark:text-slate-300">所属渠道 *</label>
              {onRequestAddChannel && !editingModel && (
                <button
                  type="button"
                  onClick={() => {
                    onClose()
                    onRequestAddChannel()
                  }}
                  className="cursor-pointer text-[11px] text-blue-600 hover:underline dark:text-blue-400"
                >
                  + 新增自定义网关
                </button>
              )}
            </div>
            <div className="flex gap-2">
              <select
                value={channelId}
                disabled={saving}
                onChange={(e) => {
                  setChannelId(e.target.value)
                  setCandidates([])
                  setSelections({})
                  setDiscoverMessage('')
                }}
                className={INPUT_CLASS}
              >
                {channels.length === 0 && <option value="">暂无渠道，请先添加</option>}
                {channels.map((ch) => (
                  <option key={ch.id} value={ch.id}>
                    {ch.name} {ch.base_url ? `(${ch.base_url})` : ''}
                  </option>
                ))}
              </select>
              {!editingModel && mode === 'batch' && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={discovering || !channelId}
                  onClick={() => void runDiscover(channelId)}
                  className="h-9 shrink-0 gap-1.5 rounded-xl px-3 text-xs cursor-pointer"
                >
                  {discovering ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <RefreshCw className="h-3.5 w-3.5" />
                  )}
                  <span>{discovering ? '拉取中…' : '拉取远程模型'}</span>
                </Button>
              )}
            </div>
          </div>

          {!editingModel && mode === 'batch' ? (
            <div className="space-y-3">
              {discoverMessage && (
                <div className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 text-[11px] text-slate-600 dark:border-slate-800 dark:bg-slate-950/50 dark:text-slate-300">
                  {discoverMessage}
                </div>
              )}

              {candidates.length === 0 ? (
                <div className="flex flex-col items-center justify-center rounded-xl border border-dashed border-slate-200 py-10 text-center dark:border-slate-800">
                  <Sparkles className="mb-2 h-6 w-6 text-slate-300 dark:text-slate-600" />
                  <p className="text-xs font-medium text-slate-600 dark:text-slate-300">
                    点击右上「拉取远程模型」读取渠道模型列表
                  </p>
                  <p className="mt-1 text-[11px] text-slate-400">
                    拉取后可按关键词搜索、多选勾选并批量加入模型库（自动识别对话/向量/重排类型）。
                  </p>
                </div>
              ) : (
                <>
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="relative flex-1 min-w-[180px]">
                      <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
                      <input
                        type="text"
                        value={discoverQuery}
                        onChange={(e) => setDiscoverQuery(e.target.value)}
                        placeholder="过滤模型 ID..."
                        className="h-8 w-full rounded-lg border border-slate-200 bg-slate-50 pl-8 pr-2 text-xs text-slate-800 placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:bg-white focus-visible:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                      />
                    </div>
                    <select
                      value={discoverKindFilter}
                      onChange={(e) => setDiscoverKindFilter(e.target.value as 'all' | ModelKind)}
                      className="h-8 rounded-lg border border-slate-200 bg-white px-2 text-xs text-slate-700 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200"
                    >
                      <option value="all">全部类型</option>
                      <option value="chat">对话</option>
                      <option value="embedding">向量</option>
                      <option value="rerank">重排</option>
                      <option value="vision">视觉</option>
                    </select>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={toggleSelectAllVisible}
                      className="h-8 text-[11px] cursor-pointer"
                    >
                      全选/反选当前
                    </Button>
                  </div>

                  <div className="max-h-72 overflow-y-auto rounded-xl border border-slate-200 divide-y divide-slate-100 dark:border-slate-800 dark:divide-slate-800">
                    {filteredCandidates.length === 0 ? (
                      <div className="py-6 text-center text-[11px] text-slate-400">没有匹配的模型</div>
                    ) : (
                      filteredCandidates.map((item) => {
                        const state = selections[item.model_name] || { selected: false, kind: item.kind }
                        const disabled = item.already_registered
                        return (
                          <div
                            key={item.model_name}
                            className={`flex items-center gap-2.5 px-3 py-2 text-xs transition-colors ${
                              disabled
                                ? 'bg-slate-50/70 opacity-60 dark:bg-slate-950/50'
                                : state.selected
                                ? 'bg-blue-50/60 dark:bg-blue-950/25'
                                : 'hover:bg-slate-50 dark:hover:bg-slate-800/40'
                            }`}
                          >
                            <button
                              type="button"
                              disabled={disabled}
                              onClick={() => toggleCandidate(item.model_name)}
                              aria-label={`选择 ${item.model_name}`}
                              className={`flex h-4 w-4 shrink-0 items-center justify-center rounded border cursor-pointer disabled:cursor-not-allowed ${
                                disabled
                                  ? 'border-slate-300 bg-slate-200 dark:border-slate-700 dark:bg-slate-800'
                                  : state.selected
                                  ? 'border-blue-600 bg-blue-600 text-white'
                                  : 'border-slate-300 bg-white dark:border-slate-600 dark:bg-slate-950'
                              }`}
                            >
                              {(state.selected || disabled) && <Check className="h-3 w-3" />}
                            </button>
                            <button
                              type="button"
                              disabled={disabled}
                              onClick={() => toggleCandidate(item.model_name)}
                              className="min-w-0 flex-1 text-left cursor-pointer disabled:cursor-not-allowed"
                            >
                              <div className="flex items-center gap-1.5">
                                <span className="truncate font-mono text-[11px] font-medium text-slate-800 dark:text-slate-100">
                                  {item.model_name}
                                </span>
                                {item.supports_vision && (
                                  <span title="支持视觉" className="text-violet-500">
                                    <Eye className="h-3 w-3" />
                                  </span>
                                )}
                                {item.supports_reasoning && (
                                  <span title="支持思考" className="text-indigo-500">
                                    <Brain className="h-3 w-3" />
                                  </span>
                                )}
                                {disabled && (
                                  <span className="rounded bg-slate-200/80 px-1.5 py-0.5 text-[9px] text-slate-600 dark:bg-slate-800 dark:text-slate-400">
                                    已添加
                                  </span>
                                )}
                              </div>
                            </button>
                            <select
                              disabled={disabled}
                              value={state.kind}
                              onChange={(e) => setCandidateKind(item.model_name, e.target.value as ModelKind)}
                              className="h-7 rounded-lg border border-slate-200 bg-white px-2 text-[11px] text-slate-700 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200"
                            >
                              {(['chat', 'embedding', 'rerank', 'vision'] as ModelKind[]).map((k) => (
                                <option key={k} value={k}>
                                  {MODEL_KIND_LABELS[k]}
                                </option>
                              ))}
                            </select>
                          </div>
                        )
                      })
                    )}
                  </div>
                </>
              )}
            </div>
          ) : (
            <div className="space-y-3.5">
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label className="mb-1 block font-medium text-slate-700 dark:text-slate-300">模型标识 (Model ID) *</label>
                  <input
                    type="text"
                    value={modelName}
                    disabled={saving}
                    maxLength={256}
                    spellCheck={false}
                    placeholder="如 zhipu/glm-5.3-flash"
                    onChange={(e) => setModelName(e.target.value)}
                    className={`${INPUT_CLASS} font-mono`}
                  />
                </div>
                <div>
                  <label className="mb-1 block font-medium text-slate-700 dark:text-slate-300">展示别名（可选）</label>
                  <input
                    type="text"
                    value={displayName}
                    disabled={saving}
                    maxLength={128}
                    placeholder="如 GLM-5.3 Flash (快)"
                    onChange={(e) => setDisplayName(e.target.value)}
                    className={INPUT_CLASS}
                  />
                </div>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                <div>
                  <label className="mb-1 block font-medium text-slate-700 dark:text-slate-300">模型类型</label>
                  <select
                    value={kind}
                    disabled={saving}
                    onChange={(e) => setKind(e.target.value as ModelKind)}
                    className={INPUT_CLASS}
                  >
                    <option value="chat">对话 (Chat)</option>
                    <option value="embedding">向量 (Embedding)</option>
                    <option value="rerank">重排 (Rerank)</option>
                    <option value="vision">视觉 (VLM)</option>
                  </select>
                </div>
                <div>
                  <label className="mb-1 block font-medium text-slate-700 dark:text-slate-300">上下文窗口 (Tokens)</label>
                  <input
                    type="number"
                    min={0}
                    max={10000000}
                    step={1024}
                    value={contextWindow}
                    disabled={saving}
                    placeholder="如 128000"
                    onChange={(e) => setContextWindow(e.target.value)}
                    className={`${INPUT_CLASS} font-mono`}
                  />
                </div>
                <div>
                  <label className="mb-1 block font-medium text-slate-700 dark:text-slate-300">协议覆写</label>
                  <select
                    value={apiProtocol}
                    disabled={saving}
                    onChange={(e) => setApiProtocol(e.target.value as '' | ApiProtocol)}
                    className={INPUT_CLASS}
                  >
                    <option value="">继承渠道设置</option>
                    <option value="auto">自动识别</option>
                    <option value="openai-completions">OpenAI Completions</option>
                    <option value="openai-responses">OpenAI Responses</option>
                    <option value="anthropic-messages">Anthropic Messages</option>
                    <option value="google-generative-ai">Google Gemini</option>
                  </select>
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-5 rounded-xl border border-slate-200/80 bg-slate-50/50 px-3.5 py-2.5 dark:border-slate-800 dark:bg-slate-950/40">
                <label className="inline-flex items-center gap-2 text-[11px] font-medium text-slate-700 dark:text-slate-300">
                  <Switch size="sm" checked={enabled} disabled={saving} onCheckedChange={setEnabled} />
                  <span>启用</span>
                </label>
                {kind === 'chat' && (
                  <>
                    <label className="inline-flex items-center gap-2 text-[11px] font-medium text-slate-700 dark:text-slate-300">
                      <Switch size="sm" checked={supportsVision} disabled={saving} onCheckedChange={setSupportsVision} />
                      <span>支持视觉输入</span>
                    </label>
                    <label className="inline-flex items-center gap-2 text-[11px] font-medium text-slate-700 dark:text-slate-300">
                      <Switch size="sm" checked={supportsReasoning} disabled={saving} onCheckedChange={setSupportsReasoning} />
                      <span>支持思考推理</span>
                    </label>
                  </>
                )}
              </div>

              <div>
                <label className="mb-1 block font-medium text-slate-700 dark:text-slate-300">备注说明（可选）</label>
                <input
                  type="text"
                  value={description}
                  disabled={saving}
                  maxLength={512}
                  placeholder="如：日常高频对话优先使用"
                  onChange={(e) => setDescription(e.target.value)}
                  className={INPUT_CLASS}
                />
              </div>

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
          )}

          {error && (
            <div role="alert" className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-[11px] text-rose-700 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-300">
              {error}
            </div>
          )}
        </div>

        <div className="flex items-center justify-between gap-2 border-t border-slate-100 p-3.5 dark:border-slate-800">
          <div>
            {editingModel && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={testing || saving}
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
            {!editingModel && mode === 'batch' ? (
              <Button
                type="button"
                size="sm"
                disabled={saving || selectedBatchItems.length === 0}
                onClick={() => void handleSaveBatch()}
                className="h-8 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
              >
                {saving ? '导入中…' : `导入所选 (${selectedBatchItems.length})`}
              </Button>
            ) : (
              <Button
                type="button"
                size="sm"
                disabled={saving}
                onClick={() => void handleSaveManual()}
                className="h-8 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
              >
                {saving ? '保存中…' : editingModel ? '保存修改' : '添加模型'}
              </Button>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}
