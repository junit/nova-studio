import React, { useEffect, useState } from 'react'
import { BookOpen, ChevronDown, ChevronUp, HelpCircle, Loader2, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { parseTagsInput, type SharedKbItem } from './types'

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
  const [showChunkOptions, setShowChunkOptions] = useState(false)
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    if (!open) return
    if (initialKb) {
      const nextSize = Number(initialKb.chunk_size) || 650
      const nextOverlap =
        typeof initialKb.chunk_overlap_lines === 'number' ? initialKb.chunk_overlap_lines : 2
      setName(initialKb.name)
      setDescription(initialKb.description || '')
      setTagsText((initialKb.tags || []).join(', '))
      setKbType(initialKb.kb_type === 'faq' ? 'faq' : 'document')
      setChunkSize(nextSize)
      setChunkOverlapLines(nextOverlap)
      setShowChunkOptions(nextSize !== 650 || nextOverlap !== 2)
    } else {
      setName('')
      setDescription('')
      setTagsText('')
      setKbType('document')
      setChunkSize(650)
      setChunkOverlapLines(2)
      setShowChunkOptions(false)
    }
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

  const handleSubmit = async () => {
    const cleanName = name.trim()
    if (!cleanName || saving) return
    const clampedChunkSize = Math.max(200, Math.min(2000, Math.round(Number(chunkSize) || 650)))
    const clampedOverlap = Math.max(0, Math.min(6, Math.round(Number(chunkOverlapLines) || 0)))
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

          {kbType !== 'faq' && (
            <div className="rounded-xl border border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/50">
              <button
                type="button"
                onClick={() => setShowChunkOptions((v) => !v)}
                aria-expanded={showChunkOptions}
                className="flex w-full items-center justify-between px-3 py-2.5 text-left cursor-pointer"
              >
                <span className="font-semibold text-slate-700 dark:text-slate-200">
                  高级切片设置
                </span>
                <span className="inline-flex items-center gap-1.5 text-[11px] text-slate-500">
                  <span className="font-mono">
                    {chunkSize} 字 / 重叠 {chunkOverlapLines} 行
                  </span>
                  {showChunkOptions ? (
                    <ChevronUp className="h-3.5 w-3.5" />
                  ) : (
                    <ChevronDown className="h-3.5 w-3.5" />
                  )}
                </span>
              </button>
              {showChunkOptions && (
                <div className="space-y-2 border-t border-slate-200/80 px-3 pb-3 pt-2.5 dark:border-slate-800">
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
                        className="h-8 w-full rounded-lg border border-slate-200 bg-white px-2.5 font-mono text-xs dark:border-slate-700 dark:bg-slate-900"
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
                        className="h-8 w-full rounded-lg border border-slate-200 bg-white px-2.5 font-mono text-xs dark:border-slate-700 dark:bg-slate-900"
                      />
                    </label>
                  </div>
                  <p className="text-[11px] text-slate-400">
                    调整切片策略后，对新添加资料生效；已有文档可在详情抽屉点击「重新切片」应用新配置。
                  </p>
                </div>
              )}
            </div>
          )}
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
