import React, { useEffect, useState } from 'react'
import { BookOpen, ChevronDown, ChevronUp, Eye, HelpCircle, Loader2, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { parseTagsInput, type SharedKbItem } from './types'

const SAMPLE_PREVIEW_MARKDOWN = `# 部署与回滚指南

在执行线上变更前，请先确认监控大盘与灰度比例。

## 回滚步骤

执行以下命令将服务回滚到上一稳定版本：

\`\`\`bash
kubectl rollout undo deployment/api-gateway -n prod
kubectl rollout status deployment/api-gateway -n prod
\`\`\`

## 关键指标阈值

| 指标 | 正常范围 | 告警阈值 |
| --- | --- | --- |
| P99 延迟 | < 120ms | >= 300ms |
| 错误率 | < 0.1% | >= 1.0% |
`

interface KbFormModalProps {
  open: boolean
  initialKb: SharedKbItem | null
  onClose: () => void
  onSaved: (kb: SharedKbItem) => void
  showToast: (toast: { type: 'success' | 'error' | 'info'; message: string }, duration?: number) => void
}

export const KbFormModal: React.FC<KbFormModalProps> = ({
  open,
  initialKb,
  onClose,
  onSaved,
  showToast,
}) => {
  const isEdit = Boolean(initialKb)
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [tagsText, setTagsText] = useState('')
  const [kbType, setKbType] = useState<'document' | 'faq'>('document')
  const [chunkSize, setChunkSize] = useState(650)
  const [chunkOverlapLines, setChunkOverlapLines] = useState(2)
  const [retrievalTopK, setRetrievalTopK] = useState(4)
  const [retrievalMinScore, setRetrievalMinScore] = useState(0.05)
  const [showChunkOptions, setShowChunkOptions] = useState(false)
  const [saving, setSaving] = useState(false)
  const [previewLoading, setPreviewLoading] = useState(false)
  const [samplePreview, setSamplePreview] = useState<{
    total_chunks: number
    avg_chars: number
    max_chars: number
    titles: string[]
  } | null>(null)

  useEffect(() => {
    if (!open) return
    if (initialKb) {
      const nextSize = Number(initialKb.chunk_size) || 650
      const nextOverlap =
        typeof initialKb.chunk_overlap_lines === 'number' ? initialKb.chunk_overlap_lines : 2
      const nextTopK =
        typeof initialKb.retrieval_top_k === 'number' ? initialKb.retrieval_top_k : 4
      const nextMinScore =
        typeof initialKb.retrieval_min_score === 'number' ? initialKb.retrieval_min_score : 0.05
      setName(initialKb.name)
      setDescription(initialKb.description || '')
      setTagsText((initialKb.tags || []).join(', '))
      setKbType(initialKb.kb_type === 'faq' ? 'faq' : 'document')
      setChunkSize(nextSize)
      setChunkOverlapLines(nextOverlap)
      setRetrievalTopK(nextTopK)
      setRetrievalMinScore(nextMinScore)
      setShowChunkOptions(nextSize !== 650 || nextOverlap !== 2 || nextTopK !== 4 || nextMinScore !== 0.05)
    } else {
      setName('')
      setDescription('')
      setTagsText('')
      setKbType('document')
      setChunkSize(650)
      setChunkOverlapLines(2)
      setRetrievalTopK(4)
      setRetrievalMinScore(0.05)
      setShowChunkOptions(false)
    }
    setSamplePreview(null)
  }, [open, initialKb])

  useEffect(() => {
    if (!open) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !saving) {
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [open, saving, onClose])

  if (!open) return null

  const handleTestChunkerSample = async () => {
    if (previewLoading) return
    const clampedSize = Math.max(200, Math.min(2000, Math.round(Number(chunkSize) || 650)))
    const clampedOverlap = Math.max(0, Math.min(6, Math.round(Number(chunkOverlapLines) || 0)))
    setPreviewLoading(true)
    try {
      const res = await fetch('/api/agent/knowledge/chunker/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          content: SAMPLE_PREVIEW_MARKDOWN,
          filename: 'sample.md',
          chunk_size: clampedSize,
          chunk_overlap_lines: clampedOverlap,
          kb_type: 'document',
        }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '测试切片失败')
      }
      setSamplePreview({
        total_chunks: Number(data?.total_chunks || 0),
        avg_chars: Number(data?.avg_chars || 0),
        max_chars: Number(data?.max_chars || 0),
        titles: Array.isArray(data?.chunks)
          ? data.chunks.map((c: any) => String(c?.title || '无标题'))
          : [],
      })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setPreviewLoading(false)
    }
  }

  const handleSubmit = async () => {
    const cleanName = name.trim()
    if (!cleanName || saving) return
    const clampedChunkSize = Math.max(200, Math.min(2000, Math.round(Number(chunkSize) || 650)))
    const clampedOverlap = Math.max(0, Math.min(6, Math.round(Number(chunkOverlapLines) || 0)))
    const clampedTopK = Math.max(1, Math.min(20, Math.round(Number(retrievalTopK) || 4)))
    const parsedMinScore = Number(retrievalMinScore)
    const clampedMinScore = Math.max(0, Math.min(1, Number.isFinite(parsedMinScore) ? parsedMinScore : 0.05))
    setSaving(true)
    try {
      const url = isEdit
        ? `/api/agent/knowledge-bases/${encodeURIComponent(initialKb!.kb_id)}`
        : '/api/agent/knowledge-bases'
      const res = await fetch(url, {
        method: isEdit ? 'PUT' : 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: cleanName,
          description: description.trim(),
          tags: parseTagsInput(tagsText),
          kb_type: kbType,
          chunk_size: kbType === 'faq' ? 650 : clampedChunkSize,
          chunk_overlap_lines: kbType === 'faq' ? 2 : clampedOverlap,
          retrieval_top_k: clampedTopK,
          retrieval_min_score: clampedMinScore,
        }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : isEdit ? '保存失败' : '创建失败')
      }
      showToast({ type: 'success', message: isEdit ? '已更新知识库设置' : '已创建共享知识库' })
      if (data.knowledge_base) {
        onSaved(data.knowledge_base as SharedKbItem)
      }
      onClose()
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setSaving(false)
    }
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={isEdit ? '编辑知识库设置' : '新建共享知识库'}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !saving) onClose()
      }}
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-xs"
    >
      <div className="w-full max-w-lg space-y-4 rounded-2xl border border-slate-200 bg-white p-5 shadow-2xl dark:border-slate-800 dark:bg-slate-900">
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">
            {isEdit ? '编辑知识库设置' : '新建共享知识库'}
          </h3>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-600 dark:hover:bg-slate-800 cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="space-y-3.5 text-xs">
          <div className="space-y-1.5">
            <span className="font-medium text-slate-700 dark:text-slate-300">知识库类型</span>
            <div className="grid grid-cols-2 gap-2">
              <button
                type="button"
                onClick={() => setKbType('document')}
                className={`flex items-center gap-2 rounded-xl border px-3 py-2 text-left transition-colors cursor-pointer ${
                  kbType === 'document'
                    ? 'border-sky-500 bg-sky-50/70 text-sky-700 dark:border-sky-500 dark:bg-sky-950/50 dark:text-sky-300'
                    : 'border-slate-200 bg-white text-slate-600 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300'
                }`}
              >
                <BookOpen className="h-4 w-4 shrink-0" />
                <div>
                  <div className="font-semibold">文档知识库</div>
                  <div className="text-[10px] opacity-75">手册、PDF、网页与在线文档</div>
                </div>
              </button>
              <button
                type="button"
                onClick={() => setKbType('faq')}
                className={`flex items-center gap-2 rounded-xl border px-3 py-2 text-left transition-colors cursor-pointer ${
                  kbType === 'faq'
                    ? 'border-amber-500 bg-amber-50/70 text-amber-700 dark:border-amber-500 dark:bg-amber-950/50 dark:text-amber-300'
                    : 'border-slate-200 bg-white text-slate-600 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300'
                }`}
              >
                <HelpCircle className="h-4 w-4 shrink-0" />
                <div>
                  <div className="font-semibold">FAQ 问答库</div>
                  <div className="text-[10px] opacity-75">标准问答与相似问整块召回</div>
                </div>
              </button>
            </div>
          </div>

          <label className="block space-y-1">
            <span className="font-medium text-slate-700 dark:text-slate-300">名称</span>
            <input
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="例如：公司安全规范、IM 排障手册"
              className="h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
          </label>

          <label className="block space-y-1">
            <span className="font-medium text-slate-700 dark:text-slate-300">简介（可选）</span>
            <textarea
              rows={2}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="说明该知识库包含哪些通用业务文档"
              className="w-full rounded-lg border border-slate-200 bg-white p-2.5 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
          </label>

          <label className="block space-y-1">
            <span className="font-medium text-slate-700 dark:text-slate-300">标签（可选，逗号分隔）</span>
            <input
              value={tagsText}
              onChange={(e) => setTagsText(e.target.value)}
              placeholder="例如：运维, 安全, SOP"
              className="h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
          </label>

          <div className="rounded-xl border border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/50">
            <button
              type="button"
              onClick={() => setShowChunkOptions((v) => !v)}
              aria-expanded={showChunkOptions}
              className="flex w-full items-center justify-between px-3 py-2.5 text-left cursor-pointer"
            >
              <span className="font-semibold text-slate-700 dark:text-slate-200">
                检索与切片设置
              </span>
              <span className="inline-flex items-center gap-1.5 text-[11px] text-slate-500">
                <span className="font-mono tabular-nums">
                  {kbType !== 'faq' ? `${chunkSize} 字 / ` : ''}Top {retrievalTopK} / 阈值 {retrievalMinScore}
                </span>
                {showChunkOptions ? (
                  <ChevronUp className="h-3.5 w-3.5" />
                ) : (
                  <ChevronDown className="h-3.5 w-3.5" />
                )}
              </span>
            </button>
            {showChunkOptions && (
              <div className="space-y-3 border-t border-slate-200/80 px-3 pb-3 pt-2.5 dark:border-slate-800">
                <div className="grid grid-cols-2 gap-3">
                  <label className="space-y-1">
                    <span className="text-[11px] text-slate-500">默认召回条数 (Top-K, 1-20)</span>
                    <input
                      type="number"
                      min={1}
                      max={20}
                      step={1}
                      value={retrievalTopK}
                      onChange={(e) => setRetrievalTopK(Number(e.target.value))}
                      className="h-8 w-full rounded-lg border border-slate-200 bg-white px-2.5 font-mono text-xs tabular-nums dark:border-slate-700 dark:bg-slate-900"
                    />
                  </label>
                  <label className="space-y-1">
                    <span className="text-[11px] text-slate-500">最低相关度阈值 (0-1)</span>
                    <input
                      type="number"
                      min={0}
                      max={1}
                      step={0.01}
                      value={retrievalMinScore}
                      onChange={(e) => setRetrievalMinScore(Number(e.target.value))}
                      className="h-8 w-full rounded-lg border border-slate-200 bg-white px-2.5 font-mono text-xs tabular-nums dark:border-slate-700 dark:bg-slate-900"
                    />
                  </label>
                </div>
                <p className="text-[11px] text-slate-400">
                  用于单库检索调试，并作为挂载到智能体联合检索时的单库条数上限与最低相关分阈值。
                </p>
                {kbType !== 'faq' && (
                  <>
                    <div className="grid grid-cols-2 gap-3">
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">切片目标长度 (200-2000 字符)</span>
                        <input
                          type="number"
                          min={200}
                          max={2000}
                          step={50}
                          value={chunkSize}
                          onChange={(e) => setChunkSize(Number(e.target.value))}
                          className="h-8 w-full rounded-lg border border-slate-200 bg-white px-2.5 font-mono text-xs tabular-nums dark:border-slate-700 dark:bg-slate-900"
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">上下文重叠行数 (0-6 行)</span>
                        <input
                          type="number"
                          min={0}
                          max={6}
                          step={1}
                          value={chunkOverlapLines}
                          onChange={(e) => setChunkOverlapLines(Number(e.target.value))}
                          className="h-8 w-full rounded-lg border border-slate-200 bg-white px-2.5 font-mono text-xs tabular-nums dark:border-slate-700 dark:bg-slate-900"
                        />
                      </label>
                    </div>
                    <p className="text-[11px] text-slate-400">
                      调整切片策略后，对新添加资料生效；已有文档可在列表点击「全部重解析」或详情抽屉点击「重新切片」应用新配置。
                    </p>
                    <div className="flex flex-wrap items-center justify-between gap-2 pt-0.5">
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={previewLoading}
                        onClick={() => void handleTestChunkerSample()}
                        className="h-7 gap-1 text-[11px] cursor-pointer"
                      >
                        {previewLoading ? <Loader2 className="h-3 w-3 animate-spin" /> : <Eye className="h-3 w-3" />}
                        <span>测试切片效果</span>
                      </Button>
                      {samplePreview && (
                        <span className="font-mono text-[11px] text-slate-500 tabular-nums">
                          样例切出 {samplePreview.total_chunks} 块 · 平均 {samplePreview.avg_chars} 字 · 最长 {samplePreview.max_chars} 字
                        </span>
                      )}
                    </div>
                    {samplePreview && samplePreview.titles.length > 0 && (
                      <div className="flex flex-wrap gap-1">
                        {samplePreview.titles.map((t, i) => (
                          <span
                            key={`${t}-${i}`}
                            className="rounded border border-slate-200 bg-white px-1.5 py-0.5 text-[10px] text-slate-600 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300"
                          >
                            #{i + 1} {t}
                          </span>
                        ))}
                      </div>
                    )}
                  </>
                )}
              </div>
            )}
          </div>
        </div>

        <div className="flex justify-end gap-2 pt-1">
          <Button type="button" variant="outline" size="sm" onClick={onClose} className="cursor-pointer">
            取消
          </Button>
          <Button
            type="button"
            size="sm"
            disabled={!name.trim() || saving}
            onClick={() => void handleSubmit()}
            className="bg-sky-600 text-white hover:bg-sky-500 cursor-pointer"
          >
            {saving && <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />}
            {saving ? (isEdit ? '保存中…' : '创建中…') : isEdit ? '保存设置' : '创建'}
          </Button>
        </div>
      </div>
    </div>
  )
}
