import React from 'react'
import { ExternalLink } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { InfoTooltip } from '@/components/ui/info-tooltip'
import { formatRetrievalModeLabel } from './constants'

export interface KbSearchResultItem {
  doc_id?: string | null
  doc_name?: string
  chunk_index?: number | null
  kb_scope?: string
  kb_id?: string | null
  kb_name?: string
  citation?: string
  title?: string
  content?: string
  score?: number
  bm25_score?: number | null
  vector_score?: number | null
  rerank_score?: number | null
  retrieval_mode?: string
  faq_direct_hit?: boolean
}

interface KbSearchResultCardProps {
  result: KbSearchResultItem
  showScopeBadge?: boolean
  onOpenResult?: (result: KbSearchResultItem) => void
}

export const KbSearchResultCard: React.FC<KbSearchResultCardProps> = ({
  result,
  showScopeBadge = false,
  onOpenResult,
}) => {
  const canOpen = Boolean(result.doc_id && onOpenResult)
  const scoreRows = [
    ...(typeof result.score === 'number' ? [{ label: '综合得分', value: String(result.score) }] : []),
    ...(typeof result.bm25_score === 'number' ? [{ label: 'BM25 词法', value: String(result.bm25_score) }] : []),
    ...(typeof result.vector_score === 'number' ? [{ label: '向量语义', value: String(result.vector_score) }] : []),
    ...(typeof result.rerank_score === 'number' ? [{ label: '重排精筛', value: String(result.rerank_score) }] : []),
    ...(result.retrieval_mode
      ? [{ label: '检索模式', value: formatRetrievalModeLabel(result.retrieval_mode) }]
      : []),
  ]

  return (
    <div className="space-y-1.5 rounded-xl border border-slate-200 bg-slate-50/80 p-2.5 text-xs dark:border-slate-800 dark:bg-slate-950/70">
      <div className="flex items-start justify-between gap-2">
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5 font-semibold text-slate-700 dark:text-slate-200">
          {showScopeBadge && (
            <span
              className={`shrink-0 rounded px-1 py-0 text-[9px] font-medium ${
                result.kb_scope === 'shared'
                  ? 'border border-purple-200/80 bg-purple-50 text-purple-700 dark:border-purple-800 dark:bg-purple-950/60 dark:text-purple-300'
                  : 'bg-slate-200/70 text-slate-600 dark:bg-slate-800 dark:text-slate-300'
              }`}
            >
              {result.kb_scope === 'shared' ? `共享库:${result.kb_name || ''}` : '私有库'}
            </span>
          )}
          {canOpen ? (
            <button
              type="button"
              onClick={() => onOpenResult?.(result)}
              className="max-w-[200px] truncate text-left hover:text-sky-600 hover:underline dark:hover:text-sky-400 cursor-pointer"
              title={`点击查看原文切片：${result.doc_name || ''}`}
            >
              {result.doc_name || '知识文档'}
            </button>
          ) : (
            <span className="max-w-[200px] truncate">{result.doc_name || '知识文档'}</span>
          )}
          {result.citation && (
            <span
              className="shrink-0 rounded border border-sky-200/80 bg-sky-50 px-1 py-0 font-mono text-[9px] font-medium text-sky-700 dark:border-sky-800/70 dark:bg-sky-950/60 dark:text-sky-300"
              title={`引用标记: ${result.citation}`}
            >
              {result.citation}
            </span>
          )}
          {result.faq_direct_hit && (
            <Badge
              variant="outline"
              className="h-4 shrink-0 border-amber-300 bg-amber-50 px-1 text-[9px] text-amber-700 dark:border-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
            >
              FAQ 直答
            </Badge>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-1">
          <InfoTooltip
            title="召回相关度打分"
            align="right"
            rows={scoreRows}
            note="分数越高表示该切片与查询越相关"
          >
            <Badge className="h-4 shrink-0 border-sky-300 bg-sky-100 px-1.5 font-mono text-[10px] tabular-nums text-sky-700 transition-colors hover:bg-sky-200/80 dark:bg-sky-950 dark:text-sky-300 dark:hover:bg-sky-900/80">
              {typeof result.score === 'number' ? result.score : result.score ?? '-'}
            </Badge>
          </InfoTooltip>
        </div>
      </div>

      {result.title && (
        <div className="truncate text-[10px] font-medium text-blue-600 dark:text-blue-400">
          {result.title}
        </div>
      )}

      <div className="max-h-36 overflow-y-auto whitespace-pre-wrap rounded-lg border border-slate-200/60 bg-white/90 p-2 font-mono text-[11px] leading-relaxed text-slate-600 dark:border-slate-800 dark:bg-slate-900/80 dark:text-slate-300">
        {result.content}
      </div>

      {canOpen && (
        <div className="flex justify-end">
          <button
            type="button"
            onClick={() => onOpenResult?.(result)}
            className="inline-flex items-center gap-1 text-[10px] font-medium text-sky-600 hover:underline dark:text-sky-400 cursor-pointer"
          >
            <ExternalLink className="h-2.5 w-2.5" />
            <span>查看原文切片</span>
          </button>
        </div>
      )}
    </div>
  )
}
