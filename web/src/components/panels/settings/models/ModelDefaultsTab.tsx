import React, { forwardRef, useCallback, useEffect, useImperativeHandle, useMemo, useState } from 'react'
import { ChevronDown, ChevronRight, Loader2, Save, SlidersHorizontal, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { SegmentedControl } from '@/components/ui/segmented-control'
import { Switch } from '@/components/ui/switch'
import { ModelSelector, type ModelSelectorOption } from '@/components/common/ModelSelector'
import {
  modelLabel,
  updateModelDefaults,
  type ModelRegistrySnapshot,
  type ModelRoleDefaultsData,
  type ModelRuntimeParamsData,
  type RegisteredModelItem,
} from '@/lib/model-registry'
import type { ReasoningEffort } from '@/components/panels/agent/drawer/types'

const INPUT_CLASS =
  'h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-xs text-slate-900 placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/20 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'

export interface ModelDefaultsTabHandle {
  save: () => Promise<void>
  reset: () => void
}

export interface ModelDefaultsFooterState {
  dirty: boolean
  saving: boolean
  error: string
  notice: string
}

interface Props {
  registry: ModelRegistrySnapshot
  onSaved: (nextRegistry: ModelRegistrySnapshot) => void
  onOpenLibrary: () => void
  onDirtyChange?: (dirty: boolean) => void
  managedByParent?: boolean
  onFooterStateChange?: (state: ModelDefaultsFooterState) => void
}

function toOptions(items: RegisteredModelItem[]): ModelSelectorOption[] {
  return items.map((item) => ({
    id: item.id,
    model_name: item.model_name,
    display_name: item.display_name,
    channel_name: item.channel_name,
    provider: item.provider_type,
    context_window: item.context_window,
    supports_vision: item.supports_vision,
    supports_reasoning: item.supports_reasoning,
    is_default: item.default_roles.includes('默认对话'),
  }))
}

export const ModelDefaultsTab = forwardRef<ModelDefaultsTabHandle, Props>(function ModelDefaultsTab(
  {
    registry,
    onSaved,
    onOpenLibrary,
    onDirtyChange,
    managedByParent = false,
    onFooterStateChange,
  },
  ref,
) {
  const [roles, setRoles] = useState<ModelRoleDefaultsData>(registry.role_defaults)
  const [params, setParams] = useState<ModelRuntimeParamsData>(registry.runtime_params)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [showAdvancedParams, setShowAdvancedParams] = useState(false)

  useEffect(() => {
    setRoles(registry.role_defaults)
    setParams(registry.runtime_params)
  }, [registry.role_defaults, registry.runtime_params])

  const dirty = useMemo(() => {
    return (
      JSON.stringify(roles) !== JSON.stringify(registry.role_defaults) ||
      JSON.stringify(params) !== JSON.stringify(registry.runtime_params)
    )
  }, [roles, params, registry.role_defaults, registry.runtime_params])

  useEffect(() => {
    onDirtyChange?.(dirty)
  }, [dirty, onDirtyChange])

  const enabledModels = useMemo(() => registry.models.filter((m) => m.enabled), [registry.models])
  const chatOptions = useMemo(() => toOptions(enabledModels.filter((m) => m.kind === 'chat')), [enabledModels])
  const embeddingOptions = useMemo(() => toOptions(enabledModels.filter((m) => m.kind === 'embedding')), [enabledModels])
  const rerankOptions = useMemo(() => toOptions(enabledModels.filter((m) => m.kind === 'rerank')), [enabledModels])
  const visionOptions = useMemo(
    () => toOptions(enabledModels.filter((m) => m.kind === 'vision' || (m.kind === 'chat' && m.supports_vision))),
    [enabledModels],
  )

  const fallbackPoolCandidates = useMemo(
    () => chatOptions.filter((opt) => opt.id !== roles.chat_model_id && !roles.fallback_model_ids.includes(opt.id)),
    [chatOptions, roles.chat_model_id, roles.fallback_model_ids],
  )

  const handleSave = useCallback(async () => {
    setSaving(true)
    setError('')
    setNotice('')
    try {
      const res = await updateModelDefaults({
        ...roles,
        ...params,
      })
      onSaved(res.registry)
      setNotice('默认配置与运行参数已保存。')
    } catch (e: any) {
      setError(e?.message || '保存失败')
    } finally {
      setSaving(false)
    }
  }, [roles, params, onSaved])

  const handleReset = useCallback(() => {
    setRoles(registry.role_defaults)
    setParams(registry.runtime_params)
    setError('')
    setNotice('')
  }, [registry.role_defaults, registry.runtime_params])

  useImperativeHandle(ref, () => ({ save: handleSave, reset: handleReset }), [handleSave, handleReset])

  useEffect(() => {
    onFooterStateChange?.({ dirty, saving, error, notice })
  }, [dirty, saving, error, notice, onFooterStateChange])

  return (
    <div className="space-y-4">
      {/* Card 1: Core Chat Model Roles */}
      <div className="rounded-xl border border-slate-200/90 bg-white shadow-2xs dark:border-slate-800 dark:bg-slate-900 divide-y divide-slate-100 dark:divide-slate-800">
        <div className="px-5 py-3.5">
          <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">核心对话模型</h4>
          <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
            统一从模型库中选用，无需重复填写接口地址和 API Key。
          </p>
        </div>

        {/* 1. Chat Model */}
        <div className="grid grid-cols-1 gap-3 px-5 py-4 md:grid-cols-[1fr_340px] md:items-center">
          <div>
            <div className="text-xs font-semibold text-slate-800 dark:text-slate-100">默认对话模型</div>
            <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
              所有未单独指定专属模型的智能体与新会话默认使用此模型。
            </p>
          </div>
          <ModelSelector
            value={roles.chat_model_id}
            options={chatOptions}
            placeholder="选择默认对话模型"
            align="right"
            disabled={saving}
            footerLabel="去模型库添加对话模型"
            onFooterAction={onOpenLibrary}
            onChange={(val) => {
              setNotice('')
              setRoles((prev) => ({
                ...prev,
                chat_model_id: val,
                fallback_model_ids: prev.fallback_model_ids.filter((id) => id !== val),
              }))
            }}
          />
        </div>

        {/* 2. Summary Model */}
        <div className="grid grid-cols-1 gap-3 px-5 py-4 md:grid-cols-[1fr_340px] md:items-center">
          <div>
            <div className="text-xs font-semibold text-slate-800 dark:text-slate-100">摘要压缩模型</div>
            <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
              用于后台历史对话语义压缩与标题摘要；留空则自动复用默认对话模型。
            </p>
          </div>
          <ModelSelector
            value={roles.summary_model_id}
            options={chatOptions}
            emptyOptionLabel="复用默认对话模型"
            allowClear
            placeholder="复用默认对话模型"
            align="right"
            disabled={saving}
            footerLabel="去模型库添加对话模型"
            onFooterAction={onOpenLibrary}
            onChange={(val) => {
              setNotice('')
              setRoles((prev) => ({ ...prev, summary_model_id: val }))
            }}
          />
        </div>

        {/* 3. Fallback Pool */}
        <div className="grid grid-cols-1 gap-3 px-5 py-4 md:grid-cols-[1fr_340px] md:items-start">
          <div>
            <div className="text-xs font-semibold text-slate-800 dark:text-slate-100">故障降级模型池</div>
            <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
              主模型限流或临时故障时按顺序自动切换（最多 5 个）。
            </p>
          </div>
          <div className="space-y-2">
            {roles.fallback_model_ids.length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {roles.fallback_model_ids.map((id) => {
                  const found = registry.models.find((m) => m.id === id)
                  return (
                    <span
                      key={id}
                      className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 px-2 py-1 font-mono text-[10px] text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
                    >
                      <span className="max-w-[180px] truncate">{found ? modelLabel(found) : id}</span>
                      <button
                        type="button"
                        onClick={() => {
                          setNotice('')
                          setRoles((prev) => ({
                            ...prev,
                            fallback_model_ids: prev.fallback_model_ids.filter((item) => item !== id),
                          }))
                        }}
                        className="cursor-pointer text-slate-400 hover:text-rose-500"
                        aria-label={`移除降级模型 ${found ? modelLabel(found) : id}`}
                      >
                        <X className="h-3 w-3" />
                      </button>
                    </span>
                  )
                })}
              </div>
            )}
            {roles.fallback_model_ids.length < 5 && (
              <ModelSelector
                value=""
                options={fallbackPoolCandidates}
                placeholder="+ 添加降级备选模型"
                align="right"
                disabled={saving || fallbackPoolCandidates.length === 0}
                onChange={(val) => {
                  if (!val) return
                  setNotice('')
                  setRoles((prev) => ({
                    ...prev,
                    fallback_model_ids: [...prev.fallback_model_ids, val].slice(0, 5),
                  }))
                }}
              />
            )}
          </div>
        </div>

      </div>

      {/* Card 2: Optional Enhancement Capability Models (unified aligned row table) */}
      <div className="rounded-xl border border-slate-200/90 bg-white shadow-2xs dark:border-slate-800 dark:bg-slate-900 divide-y divide-slate-100 dark:divide-slate-800">
        <div className="px-5 py-3.5">
          <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">增强能力模型</h4>
          <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
            可预先选好模型，通过左侧开关随时独立启停（关闭时保留已选模型）。
          </p>
        </div>

        {/* Embedding Row */}
        <div className="grid grid-cols-1 gap-3 px-5 py-4 md:grid-cols-[1fr_340px] md:items-center">
          <div className="flex items-start gap-3">
            <Switch
              size="sm"
              className="mt-0.5"
              aria-label="启用向量模型"
              checked={roles.embedding_enabled}
              disabled={saving}
              onCheckedChange={(checked) => {
                setNotice('')
                setRoles((prev) => ({ ...prev, embedding_enabled: checked }))
              }}
            />
            <div className="min-w-0">
              <div className={`text-xs font-semibold ${roles.embedding_enabled ? 'text-slate-800 dark:text-slate-100' : 'text-slate-500 dark:text-slate-400'}`}>
                知识库向量 (Embedding)
              </div>
              <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                启用后升级为 BM25 + 向量语义 RRF 混合召回，异常自动降级 BM25。
              </p>
            </div>
          </div>
          <div className="space-y-1.5">
            <ModelSelector
              value={roles.embedding_model_id}
              options={embeddingOptions}
              emptyOptionLabel="未选择"
              allowClear
              placeholder="选择向量模型"
              align="right"
              disabled={saving}
              muted={!roles.embedding_enabled}
              footerLabel="去模型库添加向量模型"
              onFooterAction={onOpenLibrary}
              onChange={(val) => {
                setNotice('')
                setRoles((prev) => ({
                  ...prev,
                  embedding_model_id: val,
                  ...(val ? {} : { embedding_enabled: false }),
                }))
              }}
            />
            {roles.embedding_enabled && !roles.embedding_model_id && (
              <p className="text-[11px] text-amber-600 dark:text-amber-400">
                请先选择一个向量模型以生效。
              </p>
            )}
          </div>
        </div>

        {/* Rerank Row (main row + aligned sub-row for Top N) */}
        <div className="px-5 py-4">
          <div className="grid grid-cols-1 gap-3 md:grid-cols-[1fr_340px] md:items-center">
            <div className="flex items-start gap-3">
              <Switch
                size="sm"
                className="mt-0.5"
                aria-label="启用重排模型"
                checked={roles.rerank_enabled}
                disabled={saving}
                onCheckedChange={(checked) => {
                  setNotice('')
                  setRoles((prev) => ({ ...prev, rerank_enabled: checked }))
                }}
              />
              <div className="min-w-0">
                <div className={`text-xs font-semibold ${roles.rerank_enabled ? 'text-slate-800 dark:text-slate-100' : 'text-slate-500 dark:text-slate-400'}`}>
                  知识库重排 (Rerank)
                </div>
                <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                  在混合召回后执行精排并截取 Top N 片段送入上下文。
                </p>
              </div>
            </div>
            <div className="space-y-1.5">
              <ModelSelector
                value={roles.rerank_model_id}
                options={rerankOptions}
                emptyOptionLabel="未选择"
                allowClear
                placeholder="选择重排模型"
                align="right"
                disabled={saving}
                muted={!roles.rerank_enabled}
                footerLabel="去模型库添加重排模型"
                onFooterAction={onOpenLibrary}
                onChange={(val) => {
                  setNotice('')
                  setRoles((prev) => ({
                    ...prev,
                    rerank_model_id: val,
                    ...(val ? {} : { rerank_enabled: false }),
                  }))
                }}
              />
              {roles.rerank_enabled && !roles.rerank_model_id && (
                <p className="text-[11px] text-amber-600 dark:text-amber-400">
                  请先选择一个重排模型以生效。
                </p>
              )}
            </div>
          </div>

          <div className="mt-3 grid grid-cols-1 gap-3 border-t border-dashed border-slate-100 pt-3 dark:border-slate-800/80 md:grid-cols-[1fr_340px] md:items-center">
            <div className="md:pl-11">
              <label
                htmlFor="defaults-rerank-top-n"
                className={`block text-[11px] font-medium ${roles.rerank_enabled ? 'text-slate-700 dark:text-slate-300' : 'text-slate-400 dark:text-slate-500'}`}
              >
                精排返回条数 (Top N)
              </label>
              <p className="mt-0.5 text-[11px] text-slate-400 dark:text-slate-500">
                精排后送入上下文的最大片段数（1~20）
              </p>
            </div>
            <div className="flex items-center md:justify-end">
              <div
                className={`inline-flex h-8 items-center overflow-hidden rounded-lg border transition-colors focus-within:border-blue-500 focus-within:ring-2 focus-within:ring-blue-500/20 ${
                  roles.rerank_enabled
                    ? 'border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-950'
                    : 'border-slate-200/80 bg-slate-50 dark:border-slate-800 dark:bg-slate-900/70'
                }`}
              >
                <input
                  id="defaults-rerank-top-n"
                  type="number"
                  min={1}
                  max={20}
                  aria-label="Rerank Top N"
                  value={Number.isFinite(roles.rerank_top_n) ? roles.rerank_top_n : 4}
                  disabled={saving}
                  onChange={(e) => {
                    setNotice('')
                    setRoles((prev) => ({ ...prev, rerank_top_n: Math.max(1, Math.min(20, Number(e.target.value) || 4)) }))
                  }}
                  className={`h-full w-16 bg-transparent px-2 text-center font-mono text-xs focus:outline-none disabled:opacity-60 ${
                    roles.rerank_enabled
                      ? 'text-slate-900 dark:text-slate-100'
                      : 'text-slate-500 dark:text-slate-400'
                  }`}
                />
                <span
                  className={`flex h-full items-center border-l px-2.5 text-[11px] ${
                    roles.rerank_enabled
                      ? 'border-slate-200 bg-slate-50 text-slate-500 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400'
                      : 'border-slate-200/80 bg-slate-100/70 text-slate-400 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-500'
                  }`}
                >
                  条
                </span>
              </div>
            </div>
          </div>
        </div>

        {/* Vision VLM Row */}
        <div className="grid grid-cols-1 gap-3 px-5 py-4 md:grid-cols-[1fr_340px] md:items-center">
          <div className="flex items-start gap-3">
            <Switch
              size="sm"
              className="mt-0.5"
              aria-label="启用视觉旁路模型"
              checked={roles.vision_enabled}
              disabled={saving}
              onCheckedChange={(checked) => {
                setNotice('')
                setRoles((prev) => ({ ...prev, vision_enabled: checked }))
              }}
            />
            <div className="min-w-0">
              <div className={`text-xs font-semibold ${roles.vision_enabled ? 'text-slate-800 dark:text-slate-100' : 'text-slate-500 dark:text-slate-400'}`}>
                视觉旁路 (VLM 读图桥接)
              </div>
              <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                主模型不支持原生看图时自动桥接读图，同时赋能 `inspect_image` 工具。
              </p>
            </div>
          </div>
          <div className="space-y-1.5">
            <ModelSelector
              value={roles.vision_model_id}
              options={visionOptions}
              emptyOptionLabel="未选择"
              allowClear
              placeholder="选择视觉或多模态模型"
              align="right"
              disabled={saving}
              muted={!roles.vision_enabled}
              footerLabel="去模型库添加视觉模型"
              onFooterAction={onOpenLibrary}
              onChange={(val) => {
                setNotice('')
                setRoles((prev) => ({
                  ...prev,
                  vision_model_id: val,
                  ...(val ? {} : { vision_enabled: false }),
                }))
              }}
            />
            {roles.vision_enabled && !roles.vision_model_id && (
              <p className="text-[11px] text-amber-600 dark:text-amber-400">
                请先选择一个视觉或多模态模型以生效。
              </p>
            )}
          </div>
        </div>
      </div>

      {/* Global Runtime Parameters (collapsed by default to cut cognitive load) */}
      <div className="overflow-hidden rounded-xl border border-slate-200/90 bg-white shadow-2xs dark:border-slate-800 dark:bg-slate-900">
        <button
          type="button"
          aria-expanded={showAdvancedParams}
          onClick={() => setShowAdvancedParams((prev) => !prev)}
          className="flex w-full cursor-pointer items-center justify-between gap-3 px-5 py-3.5 text-left transition-colors hover:bg-slate-50/70 dark:hover:bg-slate-800/40"
        >
          <div className="flex items-center gap-2">
            <SlidersHorizontal className="h-3.5 w-3.5 text-slate-500 dark:text-slate-400" />
            <div>
              <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">高级运行参数</h4>
              <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                思考：{params.reasoning_effort === 'off' ? '关闭' : params.reasoning_effort === 'low' ? '轻度' : params.reasoning_effort === 'medium' ? '中度' : params.reasoning_effort === 'high' ? '深度' : '默认'}
                {' · '}温度 {Number.isFinite(params.temperature) ? params.temperature : 0.2}
                {' · '}最多 {Number.isFinite(params.max_steps) ? params.max_steps : 30} 步
                {' · '}记忆 {Number.isFinite(params.max_context_turns) ? params.max_context_turns : 25} 轮
              </p>
            </div>
          </div>
          {showAdvancedParams ? <ChevronDown className="h-4 w-4 shrink-0 text-slate-400" /> : <ChevronRight className="h-4 w-4 shrink-0 text-slate-400" />}
        </button>

        {showAdvancedParams && (
        <div className="space-y-4 border-t border-slate-100 p-5 dark:border-slate-800">
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <div>
            <label className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">
              默认思考强度
            </label>
            <SegmentedControl
              ariaLabel="默认思考强度"
              size="sm"
              fullWidth
              value={params.reasoning_effort || 'default'}
              disabled={saving}
              onChange={(val) => {
                setNotice('')
                setParams((prev) => ({ ...prev, reasoning_effort: val as ReasoningEffort }))
              }}
              options={[
                { value: 'default', label: '默认' },
                { value: 'off', label: '关闭' },
                { value: 'low', label: '轻度' },
                { value: 'medium', label: '中度' },
                { value: 'high', label: '深度' },
              ]}
            />
          </div>

          <div>
            <label className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">
              采样温度 (0~2)
            </label>
            <input
              type="number"
              min={0}
              max={2}
              step={0.1}
              value={Number.isFinite(params.temperature) ? params.temperature : 0.2}
              disabled={saving}
              onChange={(e) => {
                setNotice('')
                setParams((prev) => ({ ...prev, temperature: e.target.valueAsNumber }))
              }}
              className={`${INPUT_CLASS} font-mono`}
            />
          </div>
        </div>

        <div className="grid grid-cols-1 gap-4 md:grid-cols-4">
          <div>
            <label className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">最大步数 (5~100)</label>
            <input
              type="number"
              min={5}
              max={100}
              value={Number.isFinite(params.max_steps) ? params.max_steps : 30}
              disabled={saving}
              onChange={(e) => {
                setNotice('')
                setParams((prev) => ({ ...prev, max_steps: e.target.valueAsNumber }))
              }}
              className={`${INPUT_CLASS} font-mono`}
            />
          </div>
          <div>
            <label className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">工作记忆轮数 (4~200)</label>
            <input
              type="number"
              min={4}
              max={200}
              value={Number.isFinite(params.max_context_turns) ? params.max_context_turns : 25}
              disabled={saving}
              onChange={(e) => {
                setNotice('')
                setParams((prev) => ({ ...prev, max_context_turns: e.target.valueAsNumber }))
              }}
              className={`${INPUT_CLASS} font-mono`}
            />
          </div>
          <div>
            <label className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">工作记忆字符预算</label>
            <input
              type="number"
              min={8000}
              max={500000}
              step={1000}
              value={Number.isFinite(params.context_budget) ? params.context_budget : 32000}
              disabled={saving}
              onChange={(e) => {
                setNotice('')
                setParams((prev) => ({ ...prev, context_budget: e.target.valueAsNumber }))
              }}
              className={`${INPUT_CLASS} font-mono`}
            />
          </div>
          <div>
            <label className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">空闲归档 (分钟)</label>
            <input
              type="number"
              min={0}
              max={10080}
              step={10}
              value={Number.isFinite(params.topic_idle_timeout_minutes) ? params.topic_idle_timeout_minutes : 240}
              disabled={saving}
              onChange={(e) => {
                setNotice('')
                setParams((prev) => ({ ...prev, topic_idle_timeout_minutes: e.target.valueAsNumber }))
              }}
              className={`${INPUT_CLASS} font-mono`}
            />
          </div>
        </div>
        </div>
        )}
      </div>

      {!managedByParent && error && (
        <div role="alert" className="rounded-xl border border-rose-200 bg-rose-50 px-3.5 py-2 text-xs text-rose-700 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-300">
          {error}
        </div>
      )}
      {!managedByParent && notice && (
        <div role="status" className="rounded-xl border border-emerald-200 bg-emerald-50 px-3.5 py-2 text-xs text-emerald-700 dark:border-emerald-900/60 dark:bg-emerald-950/30 dark:text-emerald-300">
          {notice}
        </div>
      )}

      {!managedByParent && (
        <div className="flex items-center justify-end gap-2">
          {dirty && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={saving}
              onClick={handleReset}
              className="h-8 text-xs cursor-pointer"
            >
              放弃修改
            </Button>
          )}
          <Button
            type="button"
            size="sm"
            disabled={saving || !dirty}
            onClick={() => void handleSave()}
            className="h-8 gap-1.5 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
          >
            {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
            <span>{saving ? '保存中…' : '保存默认配置'}</span>
          </Button>
        </div>
      )}
    </div>
  )
})
