import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  BookOpen,
  Check,
  Database,
  ExternalLink,
  RotateCcw,
  Search,
  X,
} from 'lucide-react'
import type {
  ActiveSessionKbEntry,
  SessionSharedKbItem,
} from '@/lib/session-knowledge'

interface SessionKnowledgeChipsProps {
  activeSharedKbs: ActiveSessionKbEntry[]
  enabledPrivateDocsCount: number
  includePrivateKb: boolean
  hasOverride: boolean
  disabled?: boolean
  onRemoveSharedKb: (kbId: string) => void
  onDisablePrivateKb: () => void
  onResetDefault: () => void
  onOpenSelector: () => void
}

const MAX_VISIBLE_SHARED_CHIPS = 3

export const SessionKnowledgeChips: React.FC<SessionKnowledgeChipsProps> = ({
  activeSharedKbs,
  enabledPrivateDocsCount,
  includePrivateKb,
  hasOverride,
  disabled = false,
  onRemoveSharedKb,
  onDisablePrivateKb,
  onResetDefault,
  onOpenSelector,
}) => {
  const [expanded, setExpanded] = useState(false)
  const showPrivateChip = includePrivateKb && enabledPrivateDocsCount > 0

  if (!hasOverride && activeSharedKbs.length === 0 && !showPrivateChip) {
    return null
  }

  const visibleShared = expanded
    ? activeSharedKbs
    : activeSharedKbs.slice(0, MAX_VISIBLE_SHARED_CHIPS)
  const hiddenCount = Math.max(0, activeSharedKbs.length - visibleShared.length)

  return (
    <div className="mb-2 flex flex-wrap items-center gap-1.5 px-1">
      {showPrivateChip && (
        <span className="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-700 shadow-2xs dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200">
          <BookOpen className="h-3 w-3 shrink-0 text-slate-500 dark:text-slate-400" />
          <span>专属文档 ({enabledPrivateDocsCount})</span>
          <button
            type="button"
            disabled={disabled}
            onClick={onDisablePrivateKb}
            className="ml-0.5 rounded-full text-slate-400 hover:text-slate-700 disabled:opacity-40 dark:hover:text-slate-200 cursor-pointer"
            title="本会话临时关闭专属文档检索"
            aria-label="本会话临时关闭专属文档检索"
          >
            <X className="h-3 w-3" />
          </button>
        </span>
      )}

      {visibleShared.map((kb) => (
        <span
          key={kb.kb_id}
          className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium shadow-2xs ${
            kb.linked
              ? 'border-blue-200 bg-blue-50/80 text-blue-700 dark:border-blue-800/80 dark:bg-blue-950/50 dark:text-blue-300'
              : 'border-emerald-200 bg-emerald-50/80 text-emerald-700 dark:border-emerald-800/80 dark:bg-emerald-950/50 dark:text-emerald-300'
          }`}
        >
          <Database className="h-3 w-3 shrink-0" />
          <span className="max-w-[140px] truncate" title={kb.name}>
            {kb.name}
          </span>
          <span
            className={`rounded px-1 text-[9px] leading-tight ${
              kb.linked
                ? 'bg-blue-100/90 text-blue-600 dark:bg-blue-900/70 dark:text-blue-200'
                : 'bg-emerald-100/90 text-emerald-600 dark:bg-emerald-900/70 dark:text-emerald-200'
            }`}
          >
            {kb.linked ? '默认' : '临时'}
          </span>
          <button
            type="button"
            disabled={disabled}
            onClick={() => onRemoveSharedKb(kb.kb_id)}
            className="ml-0.5 rounded-full hover:opacity-70 disabled:opacity-40 cursor-pointer"
            title="本会话临时移除（不影响助手默认配置）"
            aria-label={`移除知识库 ${kb.name}`}
          >
            <X className="h-3 w-3" />
          </button>
        </span>
      ))}

      {hiddenCount > 0 && (
        <button
          type="button"
          onClick={() => setExpanded(true)}
          className="rounded-full border border-slate-200 bg-slate-100 px-2 py-0.5 text-[10px] font-medium text-slate-600 hover:bg-slate-200 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300 cursor-pointer"
        >
          +{hiddenCount}
        </button>
      )}

      {expanded && activeSharedKbs.length > MAX_VISIBLE_SHARED_CHIPS && (
        <button
          type="button"
          onClick={() => setExpanded(false)}
          className="rounded-full border border-slate-200 bg-slate-100 px-2 py-0.5 text-[10px] font-medium text-slate-600 hover:bg-slate-200 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300 cursor-pointer"
        >
          收起
        </button>
      )}

      {hasOverride && activeSharedKbs.length === 0 && !showPrivateChip && (
        <button
          type="button"
          onClick={onOpenSelector}
          className="inline-flex items-center gap-1 rounded-full border border-dashed border-slate-300 bg-slate-50 px-2 py-0.5 text-[11px] text-slate-500 hover:border-blue-400 hover:text-blue-600 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400 cursor-pointer"
        >
          <Database className="h-3 w-3 shrink-0" />
          <span>知识库已临时停用</span>
        </button>
      )}

      {hasOverride && (
        <button
          type="button"
          disabled={disabled}
          onClick={onResetDefault}
          className="inline-flex items-center gap-0.5 rounded-full px-1.5 py-0.5 text-[10px] font-medium text-slate-500 hover:bg-slate-100 hover:text-blue-600 disabled:opacity-40 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-blue-400 cursor-pointer"
          title="恢复该助手默认挂载的知识库"
        >
          <RotateCcw className="h-2.5 w-2.5" />
          <span>恢复默认</span>
        </button>
      )}
    </div>
  )
}

interface SessionKnowledgePopoverProps {
  open: boolean
  onClose: () => void
  allSharedKbs: SessionSharedKbItem[]
  effectiveSharedKbIds: Set<string>
  enabledPrivateDocsCount: number
  includePrivateKb: boolean
  hasOverride: boolean
  onToggleSharedKb: (kbId: string) => void
  onTogglePrivateKb: () => void
  onResetDefault: () => void
  onClearAll: () => void
  onOpenKnowledgeCenter?: () => void
}

export const SessionKnowledgePopover: React.FC<SessionKnowledgePopoverProps> = ({
  open,
  onClose,
  allSharedKbs,
  effectiveSharedKbIds,
  enabledPrivateDocsCount,
  includePrivateKb,
  hasOverride,
  onToggleSharedKb,
  onTogglePrivateKb,
  onResetDefault,
  onClearAll,
  onOpenKnowledgeCenter,
}) => {
  const [query, setQuery] = useState('')
  const searchRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    if (!open) {
      setQuery('')
      return
    }
    const timer = window.setTimeout(() => searchRef.current?.focus(), 20)
    return () => window.clearTimeout(timer)
  }, [open])

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    if (!q) return allSharedKbs
    return allSharedKbs.filter(
      (kb) =>
        kb.name.toLowerCase().includes(q)
        || (kb.description || '').toLowerCase().includes(q),
    )
  }, [allSharedKbs, query])

  const linkedKbs = useMemo(() => filtered.filter((kb) => kb.linked), [filtered])
  const unlinkedKbs = useMemo(() => filtered.filter((kb) => !kb.linked), [filtered])

  if (!open) return null

  const renderKbRow = (kb: SessionSharedKbItem) => {
    const checked = effectiveSharedKbIds.has(kb.kb_id)
    return (
      <button
        key={kb.kb_id}
        type="button"
        onClick={() => onToggleSharedKb(kb.kb_id)}
        className={`w-full flex items-start gap-2 rounded-lg px-2 py-1.5 text-left transition-colors cursor-pointer ${
          checked
            ? kb.linked
              ? 'bg-blue-50/70 text-blue-900 dark:bg-blue-950/40 dark:text-blue-100'
              : 'bg-emerald-50/70 text-emerald-900 dark:bg-emerald-950/40 dark:text-emerald-100'
            : 'text-slate-700 hover:bg-slate-100 dark:text-slate-200 dark:hover:bg-slate-800'
        }`}
      >
        <span
          className={`mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border transition-colors ${
            checked
              ? kb.linked
                ? 'border-blue-600 bg-blue-600 text-white'
                : 'border-emerald-600 bg-emerald-600 text-white'
              : 'border-slate-300 bg-white dark:border-slate-600 dark:bg-slate-900'
          }`}
        >
          {checked && <Check className="h-2.5 w-2.5 stroke-[3]" />}
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1.5">
            <span className="truncate text-xs font-medium">{kb.name}</span>
            <span className="shrink-0 text-[10px] text-slate-400">({kb.docs_count})</span>
            {!kb.linked && checked && (
              <span className="shrink-0 rounded bg-emerald-100 px-1 text-[9px] font-medium text-emerald-700 dark:bg-emerald-900/70 dark:text-emerald-300">
                临时
              </span>
            )}
          </div>
          {kb.description && (
            <div className="truncate text-[10px] text-slate-400 dark:text-slate-500">
              {kb.description}
            </div>
          )}
        </div>
      </button>
    )
  }

  return (
    <div
      className="absolute left-0 bottom-full mb-2 w-80 max-w-[calc(100vw-32px)] rounded-xl border border-slate-200 bg-white p-2 shadow-xl z-50 text-xs dark:border-slate-800 dark:bg-slate-900"
      onKeyDown={(e) => {
        if (e.key === 'Escape') {
          e.stopPropagation()
          onClose()
        }
      }}
    >
      <div className="flex items-center justify-between gap-2 px-1 pb-1.5">
        <div className="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
          <Database className="h-3.5 w-3.5 text-blue-500" />
          <span>本会话知识库</span>
        </div>
        <span className="text-[10px] text-slate-400">仅作用于当前会话</span>
      </div>

      <div className="relative mb-2">
        <Search className="pointer-events-none absolute left-2 top-2 h-3.5 w-3.5 text-slate-400" />
        <input
          ref={searchRef}
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="搜索共享知识库…"
          className="h-7 w-full rounded-lg border border-slate-200 bg-slate-50 pl-7 pr-2.5 text-xs focus:border-blue-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950"
        />
      </div>

      <div className="max-h-64 space-y-2 overflow-y-auto pr-0.5">
        {enabledPrivateDocsCount > 0 && (
          <button
            type="button"
            onClick={onTogglePrivateKb}
            className={`w-full flex items-center justify-between gap-2 rounded-lg border px-2 py-1.5 text-left transition-colors cursor-pointer ${
              includePrivateKb
                ? 'border-slate-200 bg-slate-50 text-slate-800 dark:border-slate-700 dark:bg-slate-800/70 dark:text-slate-100'
                : 'border-dashed border-slate-200 text-slate-400 dark:border-slate-800'
            }`}
          >
            <span className="flex items-center gap-1.5 min-w-0">
              <BookOpen className="h-3.5 w-3.5 shrink-0 text-slate-500" />
              <span className="truncate font-medium">本助手专属文档 ({enabledPrivateDocsCount} 份)</span>
            </span>
            <span
              className={`flex h-4 w-4 shrink-0 items-center justify-center rounded border ${
                includePrivateKb
                  ? 'border-slate-700 bg-slate-700 text-white dark:border-slate-300 dark:bg-slate-200 dark:text-slate-900'
                  : 'border-slate-300 bg-white dark:border-slate-600 dark:bg-slate-900'
              }`}
            >
              {includePrivateKb && <Check className="h-2.5 w-2.5 stroke-[3]" />}
            </span>
          </button>
        )}

        {linkedKbs.length > 0 && (
          <div className="space-y-0.5">
            <div className="px-1.5 text-[10px] font-semibold text-blue-600 dark:text-blue-400">
              本助手已挂载 ({linkedKbs.length})
            </div>
            {linkedKbs.map(renderKbRow)}
          </div>
        )}

        {unlinkedKbs.length > 0 && (
          <div className="space-y-0.5 border-t border-slate-100 pt-1.5 dark:border-slate-800">
            <div className="px-1.5 text-[10px] font-semibold text-emerald-600 dark:text-emerald-400">
              其他共享知识库 · 可临时选用 ({unlinkedKbs.length})
            </div>
            {unlinkedKbs.map(renderKbRow)}
          </div>
        )}

        {linkedKbs.length === 0 && unlinkedKbs.length === 0 && (
          <div className="py-5 text-center text-[11px] text-slate-400">
            {query.trim() ? '没有匹配的共享知识库' : '暂无共享知识库'}
          </div>
        )}
      </div>

      <div className="mt-2 flex items-center justify-between gap-2 border-t border-slate-100 pt-2 text-[11px] dark:border-slate-800">
        <div className="flex items-center gap-2">
          <button
            type="button"
            disabled={!hasOverride}
            onClick={onResetDefault}
            className="text-slate-600 hover:text-blue-600 disabled:opacity-40 disabled:hover:text-slate-600 dark:text-slate-300 dark:hover:text-blue-400 cursor-pointer"
          >
            恢复默认
          </button>
          <button
            type="button"
            onClick={onClearAll}
            className="text-slate-500 hover:text-rose-600 dark:text-slate-400 dark:hover:text-rose-400 cursor-pointer"
          >
            全部清空
          </button>
        </div>
        {onOpenKnowledgeCenter && (
          <button
            type="button"
            onClick={() => {
              onClose()
              onOpenKnowledgeCenter()
            }}
            className="inline-flex items-center gap-0.5 text-sky-600 hover:underline dark:text-sky-400 cursor-pointer"
          >
            <span>管理知识库</span>
            <ExternalLink className="h-2.5 w-2.5" />
          </button>
        )}
      </div>
    </div>
  )
}
