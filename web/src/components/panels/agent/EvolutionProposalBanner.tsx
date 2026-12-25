import React, { useState } from 'react'
import { Check, ChevronDown, ChevronUp, Sparkles, X } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import type { EvolutionProposalItem } from './types'

interface EvolutionProposalBannerProps {
  proposals: EvolutionProposalItem[]
  busyProposalId?: string | null
  chatContainerWidthClass: string
  onAccept: (proposalId: string) => Promise<void> | void
  onDismiss: (proposalId: string) => Promise<void> | void
}

export const EvolutionProposalBanner: React.FC<EvolutionProposalBannerProps> = ({
  proposals,
  busyProposalId = null,
  chatContainerWidthClass,
  onAccept,
  onDismiss,
}) => {
  const [expanded, setExpanded] = useState(false)

  if (!proposals || proposals.length === 0) return null

  const active = proposals[0]
  const isBusy = busyProposalId === active.proposal_id
  const isRevise = active.proposal_kind === 'revise'
  const gate = active.eval_gate || {}
  const hasEvalComparison =
    gate.mode === 'static_and_eval' &&
    Number(gate.cases_evaluated || 0) > 0 &&
    typeof gate.baseline_pass_rate === 'number' &&
    typeof gate.candidate_pass_rate === 'number'

  const basePct = hasEvalComparison ? Math.round((gate.baseline_pass_rate || 0) * 100) : 0
  const candPct = hasEvalComparison ? Math.round((gate.candidate_pass_rate || 0) * 100) : 0
  const skillName = active.draft?.name || active.target_skill_name || '未命名技能'
  const skillDesc = active.draft?.description || ''
  const pythonCode = active.draft?.python_code || ''

  return (
    <div className="px-4 sm:px-6 pb-2">
      <div className={`${chatContainerWidthClass} mx-auto`}>
        <div className="rounded-xl border border-blue-200 dark:border-blue-800/80 bg-blue-50/80 dark:bg-blue-950/35 px-3.5 py-2.5 shadow-2xs">
          <div className="flex flex-wrap items-start justify-between gap-2.5">
            <div className="min-w-0 flex-1 space-y-1">
              <div className="flex items-center gap-1.5 flex-wrap">
                <Sparkles className="h-3.5 w-3.5 text-blue-600 dark:text-blue-400 shrink-0" />
                <Badge
                  variant="outline"
                  className="text-[10px] px-1.5 py-0 border-blue-300 dark:border-blue-700 text-blue-700 dark:text-blue-300 bg-white/80 dark:bg-slate-900/60"
                >
                  {isRevise ? '修订已有技能' : '沉淀新技能'}
                </Badge>
                <span className="font-mono text-xs font-semibold text-slate-800 dark:text-slate-100 truncate">
                  {skillName}
                </span>
                {proposals.length > 1 && (
                  <span className="text-[10px] text-slate-500 dark:text-slate-400">
                    1 / {proposals.length}
                  </span>
                )}
              </div>

              {skillDesc && (
                <p className="text-[11px] text-slate-600 dark:text-slate-300 line-clamp-2 leading-relaxed">
                  {skillDesc}
                </p>
              )}

              <div className="flex items-center gap-1.5 flex-wrap text-[10px]">
                {hasEvalComparison ? (
                  <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md bg-emerald-50 dark:bg-emerald-950/60 text-emerald-700 dark:text-emerald-300 border border-emerald-200 dark:border-emerald-800/70">
                    评测通过率 {basePct}% → {candPct}%
                    {typeof gate.baseline_avg_steps === 'number' && typeof gate.candidate_avg_steps === 'number'
                      ? ` · 步数 ${gate.baseline_avg_steps} → ${gate.candidate_avg_steps}`
                      : ''}
                  </span>
                ) : (
                  <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md bg-white/80 dark:bg-slate-900/60 text-slate-600 dark:text-slate-300 border border-slate-200 dark:border-slate-700">
                    已通过 AST 与静态安全扫描
                  </span>
                )}
                {pythonCode && (
                  <button
                    type="button"
                    onClick={() => setExpanded((prev) => !prev)}
                    className="inline-flex items-center gap-0.5 text-blue-600 dark:text-blue-400 hover:underline cursor-pointer"
                  >
                    {expanded ? <ChevronUp className="h-3 w-3" /> : <ChevronDown className="h-3 w-3" />}
                    <span>{expanded ? '收起代码' : '查看代码'}</span>
                  </button>
                )}
              </div>
            </div>

            <div className="flex items-center gap-1.5 shrink-0">
              <Button
                size="sm"
                variant="outline"
                disabled={isBusy}
                onClick={() => void onDismiss(active.proposal_id)}
                className="h-7 px-2.5 text-[11px] rounded-lg border-slate-200 dark:border-slate-700 bg-white/80 dark:bg-slate-900/60 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 gap-1 cursor-pointer"
                title="关闭并静默当前会话，跨会话进入退避冷却"
              >
                <X className="h-3 w-3" />
                <span>暂不提醒</span>
              </Button>
              <Button
                size="sm"
                disabled={isBusy}
                onClick={() => void onAccept(active.proposal_id)}
                className="h-7 px-2.5 text-[11px] rounded-lg bg-blue-600 hover:bg-blue-700 text-white gap-1 cursor-pointer"
              >
                <Check className="h-3 w-3" />
                <span>{isRevise ? '应用修订' : '一键采纳'}</span>
              </Button>
            </div>
          </div>

          {expanded && (
            <div className="mt-2.5 pt-2.5 border-t border-blue-200/70 dark:border-blue-800/60 space-y-1.5">
              {Array.isArray(gate.reasons) && gate.reasons.length > 0 && (
                <p className="text-[10px] text-slate-500 dark:text-slate-400">
                  校验说明：{gate.reasons.join('；')}
                </p>
              )}
              {pythonCode && (
                <pre className="max-h-48 overflow-auto rounded-lg bg-slate-950 text-slate-100 p-2.5 text-[11px] leading-relaxed font-mono">
                  {pythonCode}
                </pre>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
