import React, { useEffect, useState } from 'react'
import { BookOpen, Brain, Check, Code2, Loader2, Shield, Sparkles, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { extractApiError } from '@/lib/http'

export interface ExperienceDistillResult {
  skill_draft?: {
    name?: string
    description?: string
    code?: string
    input_schema?: Record<string, string>
  } | null
  guidelines: Array<{ instruction: string; reason: string }>
  memories: Array<{ key: string; content: string }>
  knowledge_doc: {
    filename: string
    title: string
    tags: string[]
    content: string
  } | null
}

export interface ExperienceDistillDialogProps {
  open: boolean
  botId: string
  data: ExperienceDistillResult | null
  onClose: () => void
  onCommitted: (summary: string, warnings: string[]) => void
  onOpenSkillDraft?: (draft: NonNullable<ExperienceDistillResult['skill_draft']>) => void
}

export const ExperienceDistillDialog: React.FC<ExperienceDistillDialogProps> = ({
  open,
  botId,
  data,
  onClose,
  onCommitted,
  onOpenSkillDraft,
}) => {
  const [memories, setMemories] = useState<Array<{ enabled: boolean; key: string; content: string }>>([])
  const [guidelines, setGuidelines] = useState<Array<{ enabled: boolean; instruction: string; reason: string }>>([])
  const [docEnabled, setDocEnabled] = useState(true)
  const [docFilename, setDocFilename] = useState('')
  const [docContent, setDocContent] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    if (!open || !data) return
    setError('')
    setMemories(
      (data.memories || []).map((m) => ({
        enabled: true,
        key: m.key || '',
        content: m.content || '',
      })),
    )
    setGuidelines(
      (data.guidelines || []).map((g) => ({
        enabled: true,
        instruction: g.instruction || '',
        reason: g.reason || '',
      })),
    )
    if (data.knowledge_doc) {
      setDocEnabled(true)
      setDocFilename(data.knowledge_doc.filename || 'experience.md')
      setDocContent(data.knowledge_doc.content || '')
    } else {
      setDocEnabled(false)
      setDocFilename('')
      setDocContent('')
    }
  }, [open, data])

  if (!open || !data) return null

  const selectedMemories = memories.filter((m) => m.enabled && m.key.trim() && m.content.trim())
  const selectedGuidelines = guidelines.filter((g) => g.enabled && g.instruction.trim())
  const hasDoc = docEnabled && Boolean(docFilename.trim() && docContent.trim())
  const totalSelected = selectedMemories.length + selectedGuidelines.length + (hasDoc ? 1 : 0)

  const handleCommit = async () => {
    if (totalSelected === 0 || submitting) return
    setSubmitting(true)
    setError('')
    try {
      const res = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/experience/commit`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          memories: selectedMemories.map((m) => ({ key: m.key.trim(), content: m.content.trim() })),
          guidelines: selectedGuidelines.map((g) => ({ instruction: g.instruction.trim(), reason: g.reason.trim() })),
          knowledge_doc: hasDoc
            ? {
                filename: docFilename.trim(),
                content: docContent,
                tags: data.knowledge_doc?.tags || ['经验复盘'],
              }
            : null,
        }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '沉淀经验失败'))
      }
      const json = await res.json()
      const parts: string[] = []
      if (json.saved_memories?.length) parts.push(`${json.saved_memories.length} 条记忆`)
      if (json.saved_guidelines?.length) parts.push(`${json.saved_guidelines.length} 条准则`)
      if (json.saved_knowledge_doc) parts.push('1 篇知识库复盘')
      onCommitted(
        parts.length > 0 ? `已沉淀 ${parts.join('、')}` : '已完成处理',
        Array.isArray(json.warnings) ? json.warnings : [],
      )
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : '沉淀经验失败')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 p-4 backdrop-blur-xs"
      role="dialog"
      aria-modal="true"
      aria-labelledby="exp-distill-title"
    >
      <div className="flex max-h-[88vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-xl dark:border-slate-800 dark:bg-slate-900">
        <div className="flex items-center justify-between border-b border-slate-100 px-5 py-3.5 dark:border-slate-800">
          <div className="flex items-center gap-2">
            <Sparkles className="h-4 w-4 text-blue-600 dark:text-blue-400" />
            <div>
              <h3 id="exp-distill-title" className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                经验三库联动沉淀
              </h3>
              <p className="text-[11px] text-slate-500 dark:text-slate-400">
                勾选并编辑要入库的内容，一次完成「长期记忆 × 行为准则 × 知识库」闭环沉淀（已自动脱敏密钥）
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200 cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto p-5 text-xs">
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-rose-700 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-300">
              {error}
            </div>
          )}

          {/* Optional Skill Draft shortcut */}
          {data.skill_draft && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-indigo-200/80 bg-indigo-50/60 px-3.5 py-2.5 dark:border-indigo-900/60 dark:bg-indigo-950/30">
              <div className="flex items-center gap-2 min-w-0">
                <Code2 className="h-4 w-4 shrink-0 text-indigo-600 dark:text-indigo-400" />
                <div className="min-w-0">
                  <div className="font-semibold text-indigo-900 dark:text-indigo-200 truncate">
                    同时检测到可复用脚本技能：{data.skill_draft.name || '新技能草稿'}
                  </div>
                  <div className="text-[11px] text-indigo-700/80 dark:text-indigo-300/80 truncate">
                    {data.skill_draft.description || '点击可直接打开脚本编辑器审核与安全扫描'}
                  </div>
                </div>
              </div>
              {onOpenSkillDraft && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => {
                    onOpenSkillDraft(data.skill_draft!)
                    onClose()
                  }}
                  className="h-7 text-[11px] border-indigo-300 bg-white dark:bg-slate-900 cursor-pointer shrink-0"
                >
                  审核技能草稿
                </Button>
              )}
            </div>
          )}

          {/* Guidelines */}
          <div className="space-y-2">
            <div className="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
              <Shield className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" />
              <span>行为准则（Guidelines）</span>
              <span className="text-[11px] font-normal text-slate-400">({guidelines.length})</span>
            </div>
            {guidelines.length === 0 ? (
              <div className="rounded-lg border border-dashed border-slate-200 px-3 py-2.5 text-[11px] text-slate-400 dark:border-slate-800">
                本轮未提取到新的不重复行为准则
              </div>
            ) : (
              guidelines.map((g, idx) => (
                <div
                  key={idx}
                  className="flex items-start gap-2 rounded-xl border border-slate-200 bg-slate-50/50 p-3 dark:border-slate-800 dark:bg-slate-950/40"
                >
                  <input
                    type="checkbox"
                    checked={g.enabled}
                    onChange={(e) =>
                      setGuidelines((prev) =>
                        prev.map((item, i) => (i === idx ? { ...item, enabled: e.target.checked } : item)),
                      )
                    }
                    className="mt-1 h-3.5 w-3.5 rounded border-slate-300 text-blue-600 cursor-pointer"
                  />
                  <div className="flex-1 space-y-1.5">
                    <textarea
                      rows={2}
                      value={g.instruction}
                      onChange={(e) =>
                        setGuidelines((prev) =>
                          prev.map((item, i) => (i === idx ? { ...item, instruction: e.target.value } : item)),
                        )
                      }
                      className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-900"
                    />
                    <Input
                      value={g.reason}
                      onChange={(e) =>
                        setGuidelines((prev) =>
                          prev.map((item, i) => (i === idx ? { ...item, reason: e.target.value } : item)),
                        )
                      }
                      placeholder="准则来源 / 原因"
                      className="h-7 text-[11px]"
                    />
                  </div>
                </div>
              ))
            )}
          </div>

          {/* Memories */}
          <div className="space-y-2">
            <div className="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
              <Brain className="h-3.5 w-3.5 text-violet-600 dark:text-violet-400" />
              <span>长期事实记忆（Memories）</span>
              <span className="text-[11px] font-normal text-slate-400">({memories.length})</span>
            </div>
            {memories.length === 0 ? (
              <div className="rounded-lg border border-dashed border-slate-200 px-3 py-2.5 text-[11px] text-slate-400 dark:border-slate-800">
                本轮未提取到新的事实记忆
              </div>
            ) : (
              memories.map((m, idx) => (
                <div
                  key={idx}
                  className="flex items-start gap-2 rounded-xl border border-slate-200 bg-slate-50/50 p-3 dark:border-slate-800 dark:bg-slate-950/40"
                >
                  <input
                    type="checkbox"
                    checked={m.enabled}
                    onChange={(e) =>
                      setMemories((prev) =>
                        prev.map((item, i) => (i === idx ? { ...item, enabled: e.target.checked } : item)),
                      )
                    }
                    className="mt-1 h-3.5 w-3.5 rounded border-slate-300 text-blue-600 cursor-pointer"
                  />
                  <div className="flex-1 space-y-1.5">
                    <Input
                      value={m.key}
                      onChange={(e) =>
                        setMemories((prev) =>
                          prev.map((item, i) => (i === idx ? { ...item, key: e.target.value } : item)),
                        )
                      }
                      placeholder="记忆键名"
                      className="h-7 font-mono text-[11px]"
                    />
                    <textarea
                      rows={2}
                      value={m.content}
                      onChange={(e) =>
                        setMemories((prev) =>
                          prev.map((item, i) => (i === idx ? { ...item, content: e.target.value } : item)),
                        )
                      }
                      className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-900"
                    />
                  </div>
                </div>
              ))
            )}
          </div>

          {/* Knowledge Base Postmortem */}
          {data.knowledge_doc && (
            <div className="space-y-2">
              <label className="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100 cursor-pointer">
                <input
                  type="checkbox"
                  checked={docEnabled}
                  onChange={(e) => setDocEnabled(e.target.checked)}
                  className="h-3.5 w-3.5 rounded border-slate-300 text-blue-600 cursor-pointer"
                />
                <BookOpen className="h-3.5 w-3.5 text-amber-600 dark:text-amber-400" />
                <span>知识库复盘文档（Knowledge Base）</span>
              </label>
              {docEnabled && (
                <div className="space-y-1.5 rounded-xl border border-slate-200 bg-slate-50/50 p-3 dark:border-slate-800 dark:bg-slate-950/40">
                  <Input
                    value={docFilename}
                    onChange={(e) => setDocFilename(e.target.value)}
                    placeholder="文件名（.md）"
                    className="h-7 font-mono text-[11px]"
                  />
                  <textarea
                    rows={6}
                    value={docContent}
                    onChange={(e) => setDocContent(e.target.value)}
                    className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 font-mono text-[11px] leading-relaxed dark:border-slate-700 dark:bg-slate-900"
                  />
                </div>
              )}
            </div>
          )}
        </div>

        <div className="flex items-center justify-between gap-2 border-t border-slate-100 px-5 py-3 dark:border-slate-800">
          <span className="text-[11px] text-slate-500">
            已选择 <strong className="text-slate-800 dark:text-slate-100">{totalSelected}</strong> 项待沉淀内容
          </span>
          <div className="flex items-center gap-2">
            <Button type="button" size="sm" variant="outline" onClick={onClose} className="h-8 text-xs cursor-pointer">
              取消
            </Button>
            <Button
              type="button"
              size="sm"
              disabled={totalSelected === 0 || submitting}
              onClick={() => void handleCommit()}
              className="h-8 gap-1.5 bg-blue-600 text-xs text-white hover:bg-blue-700 cursor-pointer"
            >
              {submitting ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5" />}
              <span>{submitting ? '沉淀中...' : '确认沉淀到三库'}</span>
            </Button>
          </div>
        </div>
      </div>
    </div>
  )
}
