import React, { useEffect, useMemo, useState } from 'react'
import { ChevronDown, ChevronRight, Cpu, ExternalLink, RotateCcw } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { ModelSelector, type ModelSelectorOption } from '@/components/common/ModelSelector'
import { DEFAULT_MODEL_NAME } from '@/lib/defaults'
import type { LLMConfigData, ReasoningEffort } from './types'
import type { AvailableModelCatalog } from '../AgentChatComposer'

interface Props {
  activeBot: any
  llmConfig: LLMConfigData
  availableModelCatalog?: AvailableModelCatalog
  canEdit: boolean
  onSaveBotConfig: (patch: Record<string, any>) => Promise<boolean>
  onOpenSystemModelSettings?: () => void
}

type ReasoningSelection = '' | ReasoningEffort

const REASONING_OPTIONS: Array<{ value: ReasoningSelection; label: string }> = [
  { value: '', label: '跟随全局' },
  { value: 'default', label: '模型默认' },
  { value: 'off', label: '关闭' },
  { value: 'low', label: '轻度' },
  { value: 'medium', label: '中度' },
  { value: 'high', label: '深度' },
]

export const AgentExecutionSection: React.FC<Props> = ({
  activeBot,
  llmConfig,
  availableModelCatalog,
  canEdit,
  onSaveBotConfig,
  onOpenSystemModelSettings,
}) => {
  const [maxSteps, setMaxSteps] = useState<string>('')
  const [contextBudget, setContextBudget] = useState<string>('')
  const [maxTurns, setMaxTurns] = useState<string>('')
  const [reasoning, setReasoning] = useState<ReasoningSelection>('')
  const [selectedModelId, setSelectedModelId] = useState<string>('')
  const [saving, setSaving] = useState(false)
  const [showLimits, setShowLimits] = useState<boolean>(false)

  useEffect(() => {
    setShowLimits(
      Boolean(activeBot?.max_steps || activeBot?.max_context_turns || activeBot?.context_budget),
    )
  }, [activeBot?.id, activeBot?.max_steps, activeBot?.max_context_turns, activeBot?.context_budget])

  const modelOptions = useMemo<Array<ModelSelectorOption & { modelId?: string; provider: string }>>(() => {
    const out: Array<ModelSelectorOption & { modelId?: string; provider: string }> = []
    const seen = new Set<string>()
    if (availableModelCatalog?.models && availableModelCatalog.models.length > 0) {
      for (const m of availableModelCatalog.models) {
        if (seen.has(m.id)) continue
        seen.add(m.id)
        out.push({
          id: m.id,
          modelId: m.id,
          provider: m.provider,
          model_name: m.model_name,
          display_name: m.display_name,
          channel_name: m.channel_name,
          context_window: m.context_window,
          supports_vision: m.supports_vision,
          supports_reasoning: m.supports_reasoning,
          is_default: m.is_default,
        })
      }
    } else {
      for (const prof of availableModelCatalog?.profiles || []) {
        const models = prof.models?.length ? prof.models : prof.model_name ? [prof.model_name] : []
        for (const m of models) {
          if (!m) continue
          const key = `${prof.provider}::${m}`
          if (seen.has(key)) continue
          seen.add(key)
          out.push({
            id: key,
            provider: prof.provider,
            model_name: m,
            channel_name: prof.provider_name || prof.provider,
            is_default: Boolean(prof.is_default && m === prof.model_name),
          })
        }
      }
    }
    const currentOv = activeBot?.model_override
    if (currentOv?.model_name) {
      const ovId = currentOv.model_id || ''
      const prov = currentOv.provider || availableModelCatalog?.active_provider || llmConfig.provider || ''
      const matched =
        (ovId && out.find((opt) => opt.id === ovId)) ||
        out.find(
          (opt) =>
            opt.model_name === currentOv.model_name &&
            (!prov || opt.provider.toLowerCase() === prov.toLowerCase()),
        )
      if (!matched) {
        const fallbackId = ovId || `${prov}::${currentOv.model_name}`
        out.unshift({
          id: fallbackId,
          modelId: ovId || undefined,
          provider: prov,
          model_name: currentOv.model_name,
          channel_name: prov || '自定义',
        })
      }
    }
    return out
  }, [availableModelCatalog, activeBot?.model_override, llmConfig.provider])

  useEffect(() => {
    setMaxSteps(activeBot?.max_steps != null ? String(activeBot.max_steps) : '')
    setContextBudget(activeBot?.context_budget != null ? String(activeBot.context_budget) : '')
    setMaxTurns(activeBot?.max_context_turns != null ? String(activeBot.max_context_turns) : '')
    const ov = activeBot?.model_override
    setReasoning((ov?.reasoning_effort as ReasoningEffort) || '')
    if (ov?.model_id) {
      setSelectedModelId(ov.model_id)
    } else if (ov?.model_name) {
      const prov = ov.provider || availableModelCatalog?.active_provider || llmConfig.provider || ''
      const matched = modelOptions.find(
        (opt) =>
          opt.model_name === ov.model_name &&
          (!prov || opt.provider.toLowerCase() === prov.toLowerCase()),
      )
      setSelectedModelId(matched ? matched.id : `${prov}::${ov.model_name}`)
    } else {
      setSelectedModelId('')
    }
  }, [
    activeBot?.id,
    activeBot?.max_steps,
    activeBot?.context_budget,
    activeBot?.max_context_turns,
    activeBot?.model_override?.model_id,
    activeBot?.model_override?.provider,
    activeBot?.model_override?.model_name,
    activeBot?.model_override?.reasoning_effort,
    availableModelCatalog?.active_provider,
    llmConfig.provider,
    modelOptions,
  ])

  const handleSave = async () => {
    if (!canEdit || saving) return
    setSaving(true)
    try {
      const patch: Record<string, any> = {
        max_steps: maxSteps.trim() === '' ? null : Number(maxSteps),
        context_budget: contextBudget.trim() === '' ? null : Number(contextBudget),
        max_context_turns: maxTurns.trim() === '' ? null : Number(maxTurns),
      }
      if (!selectedModelId && !reasoning) {
        patch.clear_model_override = true
      } else {
        const nextOverride: Record<string, any> = { ...(activeBot?.model_override || {}) }
        delete nextOverride.api_key_masked
        delete nextOverride.has_api_key
        if (!selectedModelId) {
          delete nextOverride.model_id
          delete nextOverride.provider
          delete nextOverride.model_name
          delete nextOverride.base_url
          delete nextOverride.api_key
          delete nextOverride.api_protocol
        } else {
          const opt = modelOptions.find((item) => item.id === selectedModelId)
          const nextProv = opt ? opt.provider : selectedModelId.includes('::') ? selectedModelId.split('::')[0] : ''
          const nextName = opt ? opt.model_name : selectedModelId.includes('::') ? selectedModelId.split('::').slice(1).join('::') : selectedModelId
          if (
            nextProv !== (activeBot?.model_override?.provider || '') ||
            nextName !== (activeBot?.model_override?.model_name || '') ||
            (opt?.modelId || '') !== (activeBot?.model_override?.model_id || '')
          ) {
            delete nextOverride.base_url
            delete nextOverride.api_key
            delete nextOverride.api_protocol
          }
          if (opt?.modelId) {
            nextOverride.model_id = opt.modelId
          } else {
            delete nextOverride.model_id
          }
          nextOverride.provider = nextProv
          nextOverride.model_name = nextName
        }
        if (reasoning) {
          nextOverride.reasoning_effort = reasoning
        } else {
          delete nextOverride.reasoning_effort
        }
        if (Object.keys(nextOverride).length === 0) {
          patch.clear_model_override = true
        } else {
          patch.model_override = nextOverride
        }
      }
      await onSaveBotConfig(patch)
    } finally {
      setSaving(false)
    }
  }

  const handleResetAll = async () => {
    if (!canEdit || saving) return
    setSaving(true)
    try {
      await onSaveBotConfig({
        clear_model_override: true,
        max_steps: null,
        context_budget: null,
        max_context_turns: null,
      })
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="space-y-3 rounded-2xl border border-slate-200 bg-white p-3.5 shadow-2xs dark:border-slate-800 dark:bg-slate-900">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <Cpu className="h-3.5 w-3.5 text-indigo-500" />
          <div>
            <div className="text-xs font-bold text-slate-800 dark:text-slate-100">模型与执行参数</div>
            <div className="text-[10px] text-slate-400">留空或选「跟随全局」则自动继承系统默认配置</div>
          </div>
        </div>
        {onOpenSystemModelSettings && (
          <button
            type="button"
            onClick={onOpenSystemModelSettings}
            className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-slate-200 px-2 py-1 text-[10px] text-blue-600 hover:bg-blue-50 dark:border-slate-700 dark:text-blue-400 dark:hover:bg-blue-950/40 cursor-pointer"
          >
            <span>管理模型库</span>
            <ExternalLink className="h-2.5 w-2.5" />
          </button>
        )}
      </div>

      <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
        <div className="space-y-1 text-[11px] sm:col-span-2">
          <span className="font-medium text-slate-600 dark:text-slate-300">专属模型覆写</span>
          <ModelSelector
            ariaLabel="专属模型覆写"
            value={selectedModelId}
            disabled={!canEdit || saving}
            emptyOptionLabel="跟随全局默认"
            emptyOptionSubtitle={availableModelCatalog?.active_model || llmConfig.model_name || DEFAULT_MODEL_NAME}
            placeholder="跟随全局默认"
            options={modelOptions}
            footerLabel={onOpenSystemModelSettings ? '去模型库添加更多模型' : undefined}
            onFooterAction={onOpenSystemModelSettings}
            onChange={(val) => setSelectedModelId(val)}
          />
        </div>

        <label className="space-y-1 text-[11px]">
          <span className="font-medium text-slate-600 dark:text-slate-300">思考强度</span>
          <select
            aria-label="思考强度"
            value={reasoning}
            disabled={!canEdit || saving}
            onChange={(e) => setReasoning(e.target.value as ReasoningSelection)}
            className="h-9 w-full rounded-xl border border-slate-200 bg-slate-50 px-2.5 text-xs text-slate-800 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
          >
            {REASONING_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>{opt.label}</option>
            ))}
          </select>
        </label>

        <div className="sm:col-span-2 rounded-lg border border-slate-200/80 bg-slate-50/50 dark:border-slate-800 dark:bg-slate-950/30">
          <button
            type="button"
            aria-expanded={showLimits}
            onClick={() => setShowLimits((prev) => !prev)}
            className="flex w-full cursor-pointer items-center justify-between px-3 py-2 text-left text-[11px] font-medium text-slate-600 hover:text-slate-900 dark:text-slate-300 dark:hover:text-slate-100"
          >
            <span>
              高级执行限制
              <span className="ml-2 font-normal text-slate-400">
                最多 {maxSteps || llmConfig.max_steps || 30} 步 · 记忆 {maxTurns || llmConfig.max_context_turns || 25} 轮
                {contextBudget ? ` · 预算 ${contextBudget} 字符` : ''}
              </span>
            </span>
            {showLimits ? <ChevronDown className="h-3.5 w-3.5 text-slate-400" /> : <ChevronRight className="h-3.5 w-3.5 text-slate-400" />}
          </button>
          {showLimits && (
            <div className="grid grid-cols-1 gap-2.5 border-t border-slate-200/70 p-3 sm:grid-cols-3 dark:border-slate-800">
              <label className="space-y-1 text-[11px]">
                <span className="font-medium text-slate-600 dark:text-slate-300">最大执行步数</span>
                <input
                  type="number"
                  min={5}
                  max={100}
                  placeholder={`全局默认 (${llmConfig.max_steps || 30})`}
                  value={maxSteps}
                  disabled={!canEdit || saving}
                  onChange={(e) => setMaxSteps(e.target.value)}
                  className="h-9 w-full rounded-xl border border-slate-200 bg-white px-2.5 text-xs text-slate-800 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                />
              </label>

              <label className="space-y-1 text-[11px]">
                <span className="font-medium text-slate-600 dark:text-slate-300">工作记忆最大轮数</span>
                <input
                  type="number"
                  min={4}
                  max={200}
                  placeholder={`全局默认 (${llmConfig.max_context_turns || 25})`}
                  value={maxTurns}
                  disabled={!canEdit || saving}
                  onChange={(e) => setMaxTurns(e.target.value)}
                  className="h-9 w-full rounded-xl border border-slate-200 bg-white px-2.5 text-xs text-slate-800 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                />
              </label>

              <label className="space-y-1 text-[11px]">
                <span className="font-medium text-slate-600 dark:text-slate-300">工作记忆字符预算</span>
                <input
                  type="number"
                  min={8000}
                  max={500000}
                  step={1000}
                  placeholder={`全局默认 (${llmConfig.context_budget || 32000})`}
                  value={contextBudget}
                  disabled={!canEdit || saving}
                  onChange={(e) => setContextBudget(e.target.value)}
                  className="h-9 w-full rounded-xl border border-slate-200 bg-white px-2.5 text-xs text-slate-800 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                />
              </label>
            </div>
          )}
        </div>
      </div>

      {canEdit && (
        <div className="flex items-center justify-end gap-2 pt-1">
          <Button type="button" variant="outline" size="sm" disabled={saving} onClick={() => void handleResetAll()} className="h-7 text-[11px] cursor-pointer">
            <RotateCcw className="mr-1 h-3 w-3" />
            恢复全局默认
          </Button>
          <Button type="button" size="sm" disabled={saving} onClick={() => void handleSave()} className="h-7 bg-blue-600 text-[11px] text-white hover:bg-blue-500 cursor-pointer">
            {saving ? '保存中…' : '保存模型与参数'}
          </Button>
        </div>
      )}
    </div>
  )
}
