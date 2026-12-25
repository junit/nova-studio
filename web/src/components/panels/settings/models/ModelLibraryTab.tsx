import React, { useMemo, useState } from 'react'
import {
  Activity,
  Brain,
  CheckCircle2,
  Eye,
  Loader2,
  Pencil,
  Plus,
  Search,
  Trash2,
  XCircle,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { FilterSegmentedBar } from '../SettingsPageShell'
import {
  formatContextWindow,
  MODEL_KIND_BADGE_CLASSES,
  MODEL_KIND_LABELS,
  modelLabel,
  type ModelKind,
  type RegisteredModelItem,
} from '@/lib/model-registry'

interface Props {
  models: RegisteredModelItem[]
  testingModelId: string | null
  testResults: Record<string, { ok: boolean; text: string }>
  onAddModel: () => void
  onEditModel: (model: RegisteredModelItem) => void
  onToggleEnabled: (model: RegisteredModelItem, enabled: boolean) => void
  onTestModel: (model: RegisteredModelItem) => void
  onDeleteModel: (model: RegisteredModelItem) => void
}

const FILTER_TABS: Array<{ value: 'all' | ModelKind; label: string }> = [
  { value: 'all', label: '全部' },
  { value: 'chat', label: '对话' },
  { value: 'embedding', label: '向量' },
  { value: 'rerank', label: '重排' },
  { value: 'vision', label: '视觉' },
]

export const ModelLibraryTab: React.FC<Props> = ({
  models,
  testingModelId,
  testResults,
  onAddModel,
  onEditModel,
  onToggleEnabled,
  onTestModel,
  onDeleteModel,
}) => {
  const [kindFilter, setKindFilter] = useState<'all' | ModelKind>('all')
  const [query, setQuery] = useState('')

  const counts = useMemo(() => {
    const map: Record<'all' | ModelKind, number> = { all: models.length, chat: 0, embedding: 0, rerank: 0, vision: 0 }
    for (const m of models) {
      map[m.kind] = (map[m.kind] || 0) + 1
    }
    return map
  }, [models])

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    return models.filter((m) => {
      if (kindFilter !== 'all' && m.kind !== kindFilter) return false
      if (!q) return true
      return (
        m.model_name.toLowerCase().includes(q) ||
        (m.display_name || '').toLowerCase().includes(q) ||
        (m.channel_name || '').toLowerCase().includes(q) ||
        (m.description || '').toLowerCase().includes(q)
      )
    })
  }, [models, kindFilter, query])

  return (
    <div className="overflow-hidden rounded-xl border border-slate-200/90 bg-white shadow-2xs dark:border-slate-800 dark:bg-slate-900">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-100 px-4 py-3 dark:border-slate-800">
        <FilterSegmentedBar
          ariaLabel="筛选模型类型"
          value={kindFilter}
          onChange={setKindFilter}
          options={FILTER_TABS.map((tab) => ({
            value: tab.value,
            label: tab.label,
            count: counts[tab.value],
          }))}
        />

        <div className="relative w-full sm:w-60">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
          <input
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="搜索模型名 / 别名 / 渠道..."
            className="h-8 w-full rounded-lg border border-slate-200 bg-slate-50/70 pl-8 pr-3 text-xs text-slate-800 placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:bg-white focus-visible:outline-none dark:border-slate-700 dark:bg-slate-950/60 dark:text-slate-100 dark:focus-visible:bg-slate-950"
          />
        </div>
      </div>

      {filtered.length === 0 ? (
        <div className="flex flex-col items-center justify-center px-4 py-12 text-center">
          <p className="text-xs font-medium text-slate-600 dark:text-slate-300">
            {query.trim() ? '没有找到匹配的模型' : '当前分类还没有模型'}
          </p>
          <p className="mt-1 text-[11px] text-slate-400">
            {query.trim() ? '试试更换搜索关键词或切换分类。' : '可以从已配置渠道批量拉取并勾选导入常用模型。'}
          </p>
          <Button type="button" size="sm" onClick={onAddModel} className="mt-4 h-8 gap-1.5 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer">
            <Plus className="h-3.5 w-3.5" />
            <span>添加模型</span>
          </Button>
        </div>
      ) : (
        <div className="divide-y divide-slate-100 dark:divide-slate-800">
          {filtered.map((item) => {
            const ctx = formatContextWindow(item.context_window)
            const testRes = testResults[item.id]
            const isTesting = testingModelId === item.id
            return (
              <div
                key={item.id}
                className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 transition-colors hover:bg-slate-50/60 dark:hover:bg-slate-800/30"
              >
                <div className="flex min-w-0 flex-1 items-start gap-3">
                  <Switch
                    size="sm"
                    className="mt-0.5"
                    aria-label={`启用 ${modelLabel(item)}`}
                    checked={Boolean(item.enabled)}
                    onCheckedChange={(checked) => onToggleEnabled(item, checked)}
                  />
                  <div className="min-w-0 flex-1 space-y-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span
                        className={`truncate text-xs font-semibold ${
                          item.enabled
                            ? 'text-slate-900 dark:text-slate-100'
                            : 'text-slate-400 dark:text-slate-500'
                        }`}
                        title={modelLabel(item)}
                      >
                        {modelLabel(item)}
                      </span>
                      <span className={`shrink-0 rounded border px-1.5 py-0.2 text-[10px] font-medium ${MODEL_KIND_BADGE_CLASSES[item.kind]}`}>
                        {MODEL_KIND_LABELS[item.kind]}
                      </span>
                      {item.default_roles.map((role) => (
                        <span
                          key={role}
                          className="rounded border border-emerald-200/80 bg-emerald-50 px-1.5 py-0.2 text-[10px] font-medium text-emerald-700 dark:border-emerald-900/60 dark:bg-emerald-950/40 dark:text-emerald-300"
                        >
                          {role}
                        </span>
                      ))}
                      {testRes && (
                        <span
                          className={`inline-flex max-w-[220px] items-center gap-1 rounded px-1.5 py-0.2 text-[10px] ${
                            testRes.ok
                              ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300'
                              : 'bg-rose-50 text-rose-700 dark:bg-rose-950/40 dark:text-rose-300'
                          }`}
                          title={testRes.text}
                        >
                          {testRes.ok ? <CheckCircle2 className="h-2.5 w-2.5 shrink-0" /> : <XCircle className="h-2.5 w-2.5 shrink-0" />}
                          <span className="truncate">{testRes.text}</span>
                        </span>
                      )}
                    </div>

                    <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-slate-500 dark:text-slate-400">
                      <span className="font-mono">{item.model_name}</span>
                      <span className="text-slate-300 dark:text-slate-700">·</span>
                      <span>{item.channel_name}</span>
                      {ctx && (
                        <>
                          <span className="text-slate-300 dark:text-slate-700">·</span>
                          <span className="font-mono">{ctx}</span>
                        </>
                      )}
                      {item.supports_vision && (
                        <span className="inline-flex items-center gap-0.5 rounded bg-slate-100 px-1.5 py-0.2 text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                          <Eye className="h-2.5 w-2.5" />
                          视觉
                        </span>
                      )}
                      {item.supports_reasoning && (
                        <span className="inline-flex items-center gap-0.5 rounded bg-blue-50 px-1.5 py-0.2 text-[10px] text-blue-600 dark:bg-blue-950/50 dark:text-blue-300">
                          <Brain className="h-2.5 w-2.5" />
                          思考
                        </span>
                      )}
                      {item.description && (
                        <span className="max-w-xs truncate text-slate-400 dark:text-slate-500" title={item.description}>
                          · {item.description}
                        </span>
                      )}
                    </div>
                  </div>
                </div>

                <div className="flex shrink-0 items-center gap-1">
                  <button
                    type="button"
                    disabled={isTesting}
                    onClick={() => onTestModel(item)}
                    className="inline-flex h-7 cursor-pointer items-center gap-1 rounded-lg px-2 text-[11px] font-medium text-slate-600 transition-colors hover:bg-slate-100 hover:text-slate-900 disabled:opacity-50 dark:text-slate-300 dark:hover:bg-slate-800"
                  >
                    {isTesting ? <Loader2 className="h-3 w-3 animate-spin" /> : <Activity className="h-3 w-3" />}
                    <span>{isTesting ? '测试中' : '测试连通'}</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => onEditModel(item)}
                    title="编辑模型"
                    aria-label={`编辑 ${modelLabel(item)}`}
                    className="cursor-pointer rounded-lg p-1.5 text-slate-500 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-slate-100"
                  >
                    <Pencil className="h-3.5 w-3.5" />
                  </button>
                  <button
                    type="button"
                    onClick={() => onDeleteModel(item)}
                    title="删除模型"
                    aria-label={`删除 ${modelLabel(item)}`}
                    className="cursor-pointer rounded-lg p-1.5 text-slate-500 hover:bg-rose-50 hover:text-rose-600 dark:text-slate-400 dark:hover:bg-rose-950/40 dark:hover:text-rose-400"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
