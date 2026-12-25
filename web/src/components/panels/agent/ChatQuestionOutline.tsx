import React, { useEffect, useMemo, useRef, useState } from 'react'
import { ArrowDown, ArrowUp, ListTree, Paperclip, Search, X } from 'lucide-react'
import type { ChatMessage } from './types'

interface ChatQuestionOutlineProps {
  messages: ChatMessage[]
  scrollContainerRef: React.RefObject<HTMLDivElement | null>
  hasMoreHistory?: boolean
  isLoadingMoreHistory?: boolean
  onLoadEarlierHistory?: () => void
  onScrollToBottom?: () => void
}

interface OutlineEntry {
  id: string
  index: number
  topicIndex: number
  topicLabel: string
  summary: string
  timeLabel: string
  attachmentsCount: number
}

function summarizeQuestion(content: string): string {
  const lines = String(content || '')
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean)
  const first = lines[0] || '(空消息)'
  return first.length > 80 ? `${first.slice(0, 80)}…` : first
}

function formatShortTime(timestamp?: string): string {
  if (!timestamp) return ''
  const date = new Date(timestamp)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
}

export function ChatQuestionOutline({
  messages,
  scrollContainerRef,
  hasMoreHistory = false,
  isLoadingMoreHistory = false,
  onLoadEarlierHistory,
  onScrollToBottom,
}: ChatQuestionOutlineProps) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [activeId, setActiveId] = useState<string | null>(null)
  const rootRef = useRef<HTMLDivElement | null>(null)
  const highlightTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const highlightedElRef = useRef<HTMLElement | null>(null)

  const { entries, hasMultipleTopics } = useMemo(() => {
    const items: OutlineEntry[] = []
    let topicIndex = 0
    let topicLabel = '当前话题'
    let qIndex = 0

    for (const msg of messages) {
      if (msg.role === 'system') {
        topicIndex += 1
        const raw = String(msg.content || '').trim()
        topicLabel = raw ? (raw.length > 24 ? `${raw.slice(0, 24)}…` : raw) : `话题 ${topicIndex + 1}`
        continue
      }
      if (msg.role !== 'user') continue
      qIndex += 1
      items.push({
        id: msg.id,
        index: qIndex,
        topicIndex,
        topicLabel,
        summary: summarizeQuestion(msg.content),
        timeLabel: formatShortTime(msg.timestamp),
        attachmentsCount: msg.attachments?.length || 0,
      })
    }

    const distinctTopics = new Set(items.map((item) => item.topicIndex))
    return { entries: items, hasMultipleTopics: distinctTopics.size > 1 }
  }, [messages])

  const filteredEntries = useMemo(() => {
    const needle = query.trim().toLowerCase()
    if (!needle) return entries
    return entries.filter(
      (item) =>
        item.summary.toLowerCase().includes(needle)
        || item.topicLabel.toLowerCase().includes(needle)
        || `#${item.index}`.includes(needle),
    )
  }, [entries, query])

  useEffect(() => {
    if (!open) return
    const handlePointerDown = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpen(false)
      }
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setOpen(false)
      }
    }
    document.addEventListener('mousedown', handlePointerDown)
    document.addEventListener('keydown', handleKeyDown)
    return () => {
      document.removeEventListener('mousedown', handlePointerDown)
      document.removeEventListener('keydown', handleKeyDown)
    }
  }, [open])

  useEffect(() => {
    return () => {
      if (highlightTimerRef.current) {
        clearTimeout(highlightTimerRef.current)
      }
      if (highlightedElRef.current) {
        highlightedElRef.current.classList.remove('ring-2', 'ring-blue-400/70', 'rounded-2xl')
        highlightedElRef.current = null
      }
    }
  }, [])

  if (entries.length < 2) {
    return null
  }

  const jumpToMessage = (messageId: string) => {
    setActiveId(messageId)
    const container = scrollContainerRef.current
    if (!container) return
    const nodes = container.querySelectorAll<HTMLElement>('[data-message-id]')
    let target: HTMLElement | null = null
    for (const node of nodes) {
      if (node.getAttribute('data-message-id') === messageId) {
        target = node
        break
      }
    }
    if (!target) return

    target.scrollIntoView({ behavior: 'smooth', block: 'center' })

    if (highlightTimerRef.current) {
      clearTimeout(highlightTimerRef.current)
    }
    if (highlightedElRef.current) {
      highlightedElRef.current.classList.remove('ring-2', 'ring-blue-400/70', 'rounded-2xl')
    }
    target.classList.add('ring-2', 'ring-blue-400/70', 'rounded-2xl')
    highlightedElRef.current = target
    highlightTimerRef.current = setTimeout(() => {
      target?.classList.remove('ring-2', 'ring-blue-400/70', 'rounded-2xl')
      if (highlightedElRef.current === target) {
        highlightedElRef.current = null
      }
    }, 1200)
  }

  let lastRenderedTopic: number | null = null

  return (
    <div ref={rootRef} className="absolute top-3 right-3 z-20 flex flex-col items-end">
      <button
        type="button"
        data-question-outline-trigger="true"
        aria-expanded={open}
        aria-label={`会话大纲（共 ${entries.length} 个提问）`}
        onClick={() => setOpen((prev) => !prev)}
        className={`h-7 px-2.5 rounded-full border backdrop-blur-xs text-[11px] font-medium flex items-center gap-1.5 shadow-sm transition-colors cursor-pointer ${
          open
            ? 'bg-blue-50/95 dark:bg-blue-950/90 border-blue-300 dark:border-blue-700 text-blue-700 dark:text-blue-300'
            : 'bg-white/90 dark:bg-slate-900/90 border-slate-200/90 dark:border-slate-800 text-slate-600 dark:text-slate-300 hover:border-blue-300 dark:hover:border-blue-700 hover:text-blue-600 dark:hover:text-blue-400'
        }`}
      >
        <ListTree className="h-3.5 w-3.5 shrink-0" />
        <span>目录</span>
        <span className="px-1.5 py-0.2 rounded-full bg-slate-100 dark:bg-slate-800 text-[10px] font-mono text-slate-500 dark:text-slate-400">
          {entries.length}
        </span>
      </button>

      {open && (
        <div
          role="region"
          aria-label="会话大纲"
          className="mt-2 w-72 max-w-[calc(100vw-32px)] max-h-[58vh] flex flex-col rounded-2xl border border-slate-200 dark:border-slate-800 bg-white/95 dark:bg-slate-900/95 backdrop-blur-sm shadow-xl overflow-hidden text-xs"
        >
          <div className="px-3 py-2 border-b border-slate-100 dark:border-slate-800 flex items-center justify-between gap-2 shrink-0">
            <div className="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
              <ListTree className="h-3.5 w-3.5 text-blue-600 dark:text-blue-400" />
              <span>会话大纲 ({entries.length})</span>
            </div>
            <button
              type="button"
              onClick={() => setOpen(false)}
              aria-label="关闭会话大纲"
              className="p-1 rounded-md text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>

          {entries.length >= 5 && (
            <div className="px-2.5 py-2 border-b border-slate-100 dark:border-slate-800 shrink-0">
              <div className="flex items-center gap-1.5 px-2 py-1 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-200/80 dark:border-slate-800">
                <Search className="h-3 w-3 text-slate-400 shrink-0" />
                <input
                  type="text"
                  value={query}
                  onChange={(event) => setQuery(event.target.value)}
                  placeholder="筛选提问关键词或序号..."
                  className="w-full bg-transparent text-[11px] text-slate-700 dark:text-slate-200 placeholder-slate-400 focus:outline-hidden"
                />
              </div>
            </div>
          )}

          <div className="flex-1 overflow-y-auto p-1.5 space-y-0.5">
            {filteredEntries.length === 0 ? (
              <div className="py-6 text-center text-[11px] text-slate-400">
                未找到匹配的提问
              </div>
            ) : (
              filteredEntries.map((item) => {
                const showTopicHeader = hasMultipleTopics && item.topicIndex !== lastRenderedTopic
                lastRenderedTopic = item.topicIndex
                const isActive = activeId === item.id

                return (
                  <React.Fragment key={item.id}>
                    {showTopicHeader && (
                      <div className="px-2 pt-2 pb-1 text-[10px] font-semibold text-slate-400 dark:text-slate-500 flex items-center gap-1.5 select-none">
                        <span className="truncate">{item.topicLabel}</span>
                        <span className="flex-1 h-px bg-slate-100 dark:bg-slate-800" />
                      </div>
                    )}
                    <button
                      type="button"
                      onClick={() => jumpToMessage(item.id)}
                      className={`w-full px-2 py-1.5 rounded-lg text-left transition-colors cursor-pointer flex items-start gap-2 ${
                        isActive
                          ? 'bg-blue-50 dark:bg-blue-950/60 text-blue-700 dark:text-blue-300'
                          : 'hover:bg-slate-100/80 dark:hover:bg-slate-800/70 text-slate-700 dark:text-slate-200'
                      }`}
                    >
                      <span className="text-[10px] font-mono text-slate-400 dark:text-slate-500 pt-0.5 shrink-0 w-5">
                        #{item.index}
                      </span>
                      <div className="min-w-0 flex-1">
                        <div className="text-[11px] leading-snug truncate" title={item.summary}>
                          {item.summary}
                        </div>
                        <div className="mt-0.5 flex items-center gap-2 text-[10px] text-slate-400 font-mono">
                          {item.timeLabel && <span>{item.timeLabel}</span>}
                          {item.attachmentsCount > 0 && (
                            <span className="inline-flex items-center gap-0.5 text-slate-500 dark:text-slate-400">
                              <Paperclip className="h-2.5 w-2.5" />
                              <span>{item.attachmentsCount}</span>
                            </span>
                          )}
                        </div>
                      </div>
                    </button>
                  </React.Fragment>
                )
              })
            )}
          </div>

          {((hasMoreHistory && onLoadEarlierHistory) || onScrollToBottom) && (
            <div className="px-2 py-1.5 border-t border-slate-100 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/50 flex items-center justify-between gap-2 shrink-0">
              {hasMoreHistory && onLoadEarlierHistory ? (
                <button
                  type="button"
                  disabled={isLoadingMoreHistory}
                  onClick={() => onLoadEarlierHistory()}
                  className="inline-flex items-center gap-1 px-2 py-1 rounded-md text-[10px] font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-200/70 dark:hover:bg-slate-800 disabled:opacity-50 cursor-pointer"
                >
                  <ArrowUp className="h-3 w-3" />
                  <span>{isLoadingMoreHistory ? '加载中…' : '加载更早历史'}</span>
                </button>
              ) : (
                <span />
              )}
              {onScrollToBottom && (
                <button
                  type="button"
                  onClick={() => {
                    onScrollToBottom()
                    setOpen(false)
                  }}
                  className="inline-flex items-center gap-1 px-2 py-1 rounded-md text-[10px] font-medium text-blue-600 dark:text-blue-400 hover:bg-blue-50 dark:hover:bg-blue-950/50 cursor-pointer"
                >
                  <ArrowDown className="h-3 w-3" />
                  <span>直达底部</span>
                </button>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
