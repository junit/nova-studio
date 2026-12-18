import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { ArrowRight, Loader2, Quote, RefreshCw, Search, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { highlightSnippetParts } from '@/lib/skill-security-ui'
import { getAccessToken } from '@/lib/auth'

export interface HistorySearchHit {
  bot_id: string
  bot_name?: string
  message_id: string
  role: string
  created_at: string
  score: number
  snippet: string
}

interface AgentHistorySearchDialogProps {
  isOpen: boolean
  activeBotId: string
  activeBotName: string
  onClose: () => void
  onInsertQuote: (quoteText: string, hit: HistorySearchHit) => void
  onSwitchBot: (botId: string) => void
}

export function AgentHistorySearchDialog({
  isOpen,
  activeBotId,
  activeBotName,
  onClose,
  onInsertQuote,
  onSwitchBot,
}: AgentHistorySearchDialogProps) {
  const [query, setQuery] = useState('')
  const [scope, setScope] = useState<'current_bot' | 'all_bots'>('current_bot')
  const [results, setResults] = useState<HistorySearchHit[]>([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [searchedQuery, setSearchedQuery] = useState('')
  const [attempt, setAttempt] = useState(0)

  const inputRef = useRef<HTMLInputElement>(null)
  const epochRef = useRef(0)
  const identityRef = useRef(getAccessToken())

  useEffect(() => {
    if (!isOpen) return
    identityRef.current = getAccessToken()
    const focusTimer = setTimeout(() => inputRef.current?.focus(), 20)
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => {
      clearTimeout(focusTimer)
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [isOpen, onClose])

  useEffect(() => {
    if (!isOpen || !activeBotId) return
    const trimmed = query.trim()
    if (!trimmed) {
      epochRef.current++
      setResults([])
      setError('')
      setLoading(false)
      setSearchedQuery('')
      return
    }

    const reqId = ++epochRef.current
    const controller = new AbortController()
    const debounceMs = attempt > 0 ? 0 : 240
    const debounceTimer = setTimeout(() => {
      const timeoutTimer = setTimeout(() => controller.abort(), 12000)
      setLoading(true)
      setError('')
      const params = new URLSearchParams({
        q: trimmed,
        limit: '15',
        all_bots: scope === 'all_bots' ? 'true' : 'false',
      })
      void fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/history/search?${params.toString()}`, {
        signal: controller.signal,
      })
        .then(async (resp) => {
          const data = await resp.json()
          if (!resp.ok) {
            throw new Error(typeof data.detail === 'string' ? data.detail : '历史会话检索失败')
          }
          if (reqId === epochRef.current && identityRef.current === getAccessToken()) {
            setResults(Array.isArray(data.results) ? (data.results as HistorySearchHit[]) : [])
            setSearchedQuery(trimmed)
          }
        })
        .catch((err) => {
          if (reqId === epochRef.current && !controller.signal.aborted && identityRef.current === getAccessToken()) {
            setError(err instanceof Error ? err.message : '历史会话检索失败')
          }
        })
        .finally(() => {
          clearTimeout(timeoutTimer)
          if (reqId === epochRef.current) {
            setLoading(false)
          }
        })
    }, debounceMs)

    return () => {
      clearTimeout(debounceTimer)
      controller.abort()
    }
  }, [isOpen, activeBotId, query, scope, attempt])

  if (!isOpen) return null

  return createPortal(
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/55 backdrop-blur-xs p-3 sm:p-4"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="跨会话历史检索"
        className="w-full max-w-2xl max-h-[86vh] flex flex-col rounded-2xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-2xl overflow-hidden"
      >
        {/* Header & Search Controls */}
        <div className="px-4 py-3 border-b border-slate-200 dark:border-slate-800 space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <Search className="h-4 w-4 text-blue-600 dark:text-blue-400 shrink-0" />
              <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100 truncate">
                历史会话检索
              </h3>
              <span className="text-[11px] text-slate-400 dark:text-slate-500 hidden sm:inline">
                支持错误码、群 ID、域名与排障结论关键词（自动脱敏）
              </span>
            </div>
            <button
              type="button"
              onClick={onClose}
              aria-label="关闭检索弹窗"
              className="p-1 rounded-lg text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
            >
              <X className="h-4 w-4" />
            </button>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <div className="relative flex-1 min-w-[200px]">
              <Search className="h-3.5 w-3.5 text-slate-400 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
              <input
                ref={inputRef}
                type="text"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && query.trim()) {
                    e.preventDefault()
                    setAttempt((n) => n + 1)
                  }
                }}
                placeholder="输入关键词，如 @TGS#、502、DropLiveStream 或排障结论…"
                className="w-full pl-8 pr-8 py-1.5 rounded-lg border border-slate-300 dark:border-slate-700 bg-transparent text-xs text-slate-900 dark:text-slate-100 placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-blue-500/40"
              />
              {query && (
                <button
                  type="button"
                  onClick={() => setQuery('')}
                  aria-label="清空搜索词"
                  className="absolute right-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              )}
            </div>

            <div className="inline-flex rounded-lg bg-slate-100 dark:bg-slate-800 p-0.5 text-[11px] shrink-0">
              <button
                type="button"
                onClick={() => setScope('current_bot')}
                className={`px-2.5 py-1 rounded-md font-medium transition-colors cursor-pointer ${
                  scope === 'current_bot'
                    ? 'bg-white dark:bg-slate-900 text-slate-900 dark:text-slate-100 shadow-2xs'
                    : 'text-slate-500 hover:text-slate-700 dark:text-slate-400 dark:hover:text-slate-200'
                }`}
              >
                仅 {activeBotName || '当前助手'}
              </button>
              <button
                type="button"
                onClick={() => setScope('all_bots')}
                className={`px-2.5 py-1 rounded-md font-medium transition-colors cursor-pointer ${
                  scope === 'all_bots'
                    ? 'bg-white dark:bg-slate-900 text-slate-900 dark:text-slate-100 shadow-2xs'
                    : 'text-slate-500 hover:text-slate-700 dark:text-slate-400 dark:hover:text-slate-200'
                }`}
              >
                全部可访问智能体
              </button>
            </div>
          </div>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto px-4 py-3">
          {!query.trim() ? (
            <div className="py-12 text-center space-y-1.5 text-xs text-slate-400 dark:text-slate-500">
              <p className="font-medium text-slate-600 dark:text-slate-300">检索跨话题留存的历史排障记录</p>
              <p>命中结果严格隔离当前用户与租户边界，可一键引用到输入框或跳转至来源智能体。</p>
            </div>
          ) : loading ? (
            <div className="py-12 flex items-center justify-center gap-2 text-xs text-slate-500">
              <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
              <span>正在检索历史会话…</span>
            </div>
          ) : error ? (
            <div className="py-8 flex flex-col items-center justify-center gap-2.5 text-xs text-red-600 dark:text-red-400">
              <p>{error}</p>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => setAttempt((n) => n + 1)}
                className="text-xs cursor-pointer"
              >
                <RefreshCw className="h-3.5 w-3.5 mr-1.5" />
                <span>重试检索</span>
              </Button>
            </div>
          ) : results.length === 0 ? (
            <div className="py-12 text-center space-y-1 text-xs text-slate-400 dark:text-slate-500">
              <p className="text-slate-600 dark:text-slate-300 font-medium">
                未检索到与“{searchedQuery || query.trim()}”匹配的记录
              </p>
              {scope === 'current_bot' && (
                <p>
                  可切换为
                  <button
                    type="button"
                    onClick={() => setScope('all_bots')}
                    className="mx-1 text-blue-600 dark:text-blue-400 hover:underline cursor-pointer"
                  >
                    全部可访问智能体
                  </button>
                  再试试。
                </p>
              )}
            </div>
          ) : (
            <div className="divide-y divide-slate-200 dark:divide-slate-800 border border-slate-200 dark:border-slate-800 rounded-xl">
              {results.map((hit) => {
                const parts = highlightSnippetParts(hit.snippet, searchedQuery || query.trim())
                const formattedTime = (hit.created_at || '').replace('T', ' ').slice(0, 19)
                const isOtherBot = hit.bot_id && hit.bot_id !== activeBotId
                return (
                  <div key={`${hit.bot_id}:${hit.message_id}`} className="p-3 space-y-2 text-xs">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2 min-w-0">
                        <span
                          className={`px-1.5 py-0.5 rounded font-medium text-[10px] ${
                            hit.role === 'user'
                              ? 'bg-blue-50 text-blue-700 dark:bg-blue-950/60 dark:text-blue-300'
                              : 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300'
                          }`}
                        >
                          {hit.role === 'user' ? '用户提问' : '智能体结论'}
                        </span>
                        <span className="font-medium text-slate-800 dark:text-slate-200 truncate">
                          {hit.bot_name || hit.bot_id}
                        </span>
                      </div>
                      <span className="font-mono text-[10px] text-slate-400 tabular-nums shrink-0">
                        {formattedTime || '-'}
                      </span>
                    </div>

                    <p className="text-slate-700 dark:text-slate-300 leading-relaxed whitespace-pre-wrap break-words">
                      {parts.map((part, idx) =>
                        part.highlighted ? (
                          <mark
                            key={idx}
                            className="px-0.5 rounded bg-amber-200/80 dark:bg-amber-700/60 text-slate-900 dark:text-slate-100"
                          >
                            {part.text}
                          </mark>
                        ) : (
                          <span key={idx}>{part.text}</span>
                        ),
                      )}
                    </p>

                    <div className="flex flex-wrap items-center justify-end gap-2 pt-0.5">
                      <button
                        type="button"
                        onClick={() => {
                          onInsertQuote(hit.snippet, hit)
                          onClose()
                        }}
                        className="inline-flex items-center gap-1 px-2 py-1 rounded-md text-[11px] font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
                      >
                        <Quote className="h-3 w-3 text-blue-500" />
                        <span>引用到输入框</span>
                      </button>
                      {isOtherBot && (
                        <button
                          type="button"
                          onClick={() => {
                            onSwitchBot(hit.bot_id)
                            onClose()
                          }}
                          className="inline-flex items-center gap-1 px-2 py-1 rounded-md text-[11px] font-medium text-blue-600 dark:text-blue-400 hover:bg-blue-50 dark:hover:bg-blue-950/50 cursor-pointer"
                        >
                          <span>切换至该智能体</span>
                          <ArrowRight className="h-3 w-3" />
                        </button>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          )}
        </div>
      </div>
    </div>,
    document.body,
  )
}
