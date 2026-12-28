import { useEffect, useRef, useState } from 'react'
import { AlertTriangle, BookOpen, ExternalLink, FileText, X } from 'lucide-react'
import type { CitationAudit, CitationItem } from './types'

interface CitationPopoverBarProps {
  citations?: CitationItem[]
  content?: string
  citationAudit?: CitationAudit
  onOpenSourceDoc?: (citation: CitationItem) => void
}

export function CitationPopoverBar({ citations, content, citationAudit, onOpenSourceDoc }: CitationPopoverBarProps) {
  const [activeCitation, setActiveCitation] = useState<CitationItem | null>(null)
  const containerRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    if (!activeCitation) return
    const handlePointerDown = (event: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(event.target as Node)) {
        setActiveCitation(null)
      }
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setActiveCitation(null)
      }
    }
    document.addEventListener('mousedown', handlePointerDown)
    document.addEventListener('keydown', handleKeyDown)
    return () => {
      document.removeEventListener('mousedown', handlePointerDown)
      document.removeEventListener('keydown', handleKeyDown)
    }
  }, [activeCitation])

  const unverifiedRefs = citationAudit?.unverified_refs || []
  const hasCitations = Boolean(citations && citations.length > 0)
  if (!hasCitations && unverifiedRefs.length === 0) {
    return null
  }

  const bodyText = String(content || '')

  return (
    <div ref={containerRef} className="mt-3 pt-2.5 border-t border-slate-100 dark:border-slate-800/80 not-prose space-y-2">
      {unverifiedRefs.length > 0 && (
        <div
          role="status"
          className="flex items-start gap-1.5 rounded-lg border border-amber-200 bg-amber-50/80 px-2.5 py-1.5 text-[11px] text-amber-800 dark:border-amber-900/60 dark:bg-amber-950/35 dark:text-amber-200"
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600 dark:text-amber-400" />
          <span className="break-words">
            含 <span className="font-mono font-semibold tabular-nums">{unverifiedRefs.length}</span> 处未核实引用（本次检索未命中）：{unverifiedRefs.join('、')}
          </span>
        </div>
      )}
      {hasCitations && (
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="inline-flex items-center gap-1 text-[10px] font-semibold text-slate-500 dark:text-slate-400 mr-0.5">
          <BookOpen className="h-3 w-3 text-emerald-600 dark:text-emerald-400" />
          <span>知识引用 ({citations!.length})</span>
        </span>
        {citations!.map((item, idx) => {
          const isOpen = activeCitation?.citation === item.citation
          const referenced = Boolean(item.verified_in_answer) || Boolean(item.citation && bodyText.includes(item.citation))
          return (
            <button
              key={`${item.citation}-${idx}`}
              type="button"
              onClick={() => setActiveCitation(isOpen ? null : item)}
              className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-md border text-[10px] font-mono transition-colors cursor-pointer max-w-[220px] ${
                isOpen
                  ? 'border-emerald-400 bg-emerald-50 text-emerald-800 dark:border-emerald-700 dark:bg-emerald-950/70 dark:text-emerald-200'
                  : referenced
                  ? 'border-emerald-200 bg-emerald-50/70 text-emerald-700 hover:border-emerald-400 dark:border-emerald-800/80 dark:bg-emerald-950/40 dark:text-emerald-300'
                  : 'border-slate-200 bg-slate-50 text-slate-600 hover:border-emerald-300 dark:border-slate-700 dark:bg-slate-800/70 dark:text-slate-300'
              }`}
              title={`点击查看原文切片：${item.title || item.doc_name}`}
            >
              <span className="font-semibold">[{idx + 1}]</span>
              <span className="truncate">{item.doc_name}#{item.chunk_index ?? 0}</span>
            </button>
          )
        })}
      </div>
      )}

      {activeCitation && (
        <div
          role="region"
          aria-label={`引用原文 ${activeCitation.citation}`}
          className="rounded-xl border border-emerald-200/90 dark:border-emerald-800/80 bg-emerald-50/40 dark:bg-emerald-950/25 p-3 space-y-1.5 text-[11px]"
        >
          <div className="flex items-start justify-between gap-2">
            <div className="min-w-0 flex-1 space-y-0.5">
              <div className="flex flex-wrap items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
                <FileText className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400 shrink-0" />
                <span className="truncate">{activeCitation.doc_name}</span>
                <span className="font-mono text-[10px] text-emerald-700 dark:text-emerald-300">
                  #{activeCitation.chunk_index ?? 0}
                </span>
                {activeCitation.kb_name && (
                  <span className="px-1.5 py-0.2 rounded bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 text-[10px] font-medium text-slate-600 dark:text-slate-300">
                    {activeCitation.kb_name}
                  </span>
                )}
                {typeof activeCitation.score === 'number' && (
                  <span className="px-1.5 py-0.2 rounded bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 font-mono text-[10px] text-slate-500">
                    相关度 {activeCitation.score.toFixed(3)}
                  </span>
                )}
                {activeCitation.retrieval_mode && (
                  <span className="px-1.5 py-0.2 rounded bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 font-mono text-[10px] text-slate-500">
                    {activeCitation.retrieval_mode}
                  </span>
                )}
              </div>
              {activeCitation.title && (
                <div className="text-[10px] text-slate-500 dark:text-slate-400 truncate">
                  {activeCitation.title}
                </div>
              )}
            </div>
            <div className="flex shrink-0 items-center gap-1">
              {onOpenSourceDoc && activeCitation.doc_id && (
                <button
                  type="button"
                  onClick={() => onOpenSourceDoc(activeCitation)}
                  className="inline-flex items-center gap-1 rounded-md border border-emerald-300/80 bg-white px-2 py-0.5 text-[10px] font-medium text-emerald-700 hover:bg-emerald-50 dark:border-emerald-800 dark:bg-slate-900 dark:text-emerald-300 dark:hover:bg-emerald-950/60 cursor-pointer"
                >
                  <ExternalLink className="h-3 w-3" />
                  <span>查看原文切片</span>
                </button>
              )}
              <button
                type="button"
                onClick={() => setActiveCitation(null)}
                aria-label="关闭引用原文"
                className="p-0.5 rounded hover:bg-emerald-100 dark:hover:bg-emerald-900/50 text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 cursor-pointer"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
          <div className="max-h-48 overflow-y-auto whitespace-pre-wrap rounded-lg bg-white/90 dark:bg-slate-900/90 border border-slate-200/70 dark:border-slate-800 p-2.5 text-[11px] leading-relaxed text-slate-700 dark:text-slate-200 select-text">
            {activeCitation.content}
          </div>
        </div>
      )}
    </div>
  )
}
