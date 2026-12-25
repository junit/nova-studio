import { useEffect, useRef, useState } from 'react'
import { getAccessToken } from '@/lib/auth'
import { McpInputCard, type McpInputRequest } from './McpInputCard'

/** The local invocation owner polls SQLite; any HTTP worker can accept a reply. */
export function McpInputInbox({ botId, runId = '' }: { botId: string; runId?: string }) {
  const identity = getAccessToken()
  const [requests, setRequests] = useState<McpInputRequest[]>([])
  const [error, setError] = useState('')
  const [retrying, setRetrying] = useState(false)
  const epoch = useRef(0)
  const settled = useRef(new Set<string>())
  const reload = useRef<() => void>(() => {})

  useEffect(() => {
    const generation = ++epoch.current
    let alive = true, timer: ReturnType<typeof setTimeout> | undefined
    let authorized = true
    let hasBindings = true
    let consecutiveFailures = 0
    let activeRequestCount = 0
    let controller: AbortController | undefined
    let readEpoch = 0
    const current = () => alive && generation === epoch.current && identity === getAccessToken()
    settled.current = new Set()
    setRequests([])
    setError('')
    setRetrying(false)

    async function poll() {
      if (!current() || !authorized || !botId) return
      clearTimeout(timer)
      controller?.abort()
      const abort = new AbortController()
      controller = abort
      const at = ++readEpoch
      let timedOut = false
      const deadline = setTimeout(() => { timedOut = true; abort.abort() }, 10000)
      const clearDeadline = () => clearTimeout(deadline)
      abort.signal.addEventListener('abort', clearDeadline, { once: true })
      try {
        const url = `/api/extensions/inputs?bot_id=${encodeURIComponent(botId)}${runId ? `&run_id=${encodeURIComponent(runId)}` : ''}`
        const response = await fetch(url, {
          signal: abort.signal, cache: 'no-store', headers: identity ? { Authorization: `Bearer ${identity}` } : {},
        })
        if (!current() || at !== readEpoch || abort.signal.aborted) return
        if (response.status === 401 || response.status === 403) {
          authorized = false
          setRetrying(false)
          if (current() && at === readEpoch) {
            activeRequestCount = 0
            setRequests([])
          }
          return
        }
        if (!response.ok) throw new Error('待处理输入暂时无法同步，请稍后重试')
        const data = await response.json()
        if (current() && at === readEpoch && !abort.signal.aborted) {
          const nextRequests = (data.requests as McpInputRequest[]).filter(request => !settled.current.has(request.id))
          consecutiveFailures = 0
          activeRequestCount = nextRequests.length
          setRetrying(false)
          setRequests(nextRequests)
          setError('')
          if (data.has_mcp_bindings === false && (data.requests as McpInputRequest[]).length === 0) hasBindings = false
        }
      } catch (cause) {
        if (current() && at === readEpoch && (!abort.signal.aborted || timedOut)) {
          setRetrying(false)
          consecutiveFailures += 1
          if (!timedOut || activeRequestCount > 0 || consecutiveFailures >= 2) {
            setError(timedOut ? '待处理输入同步超时，将自动重试' : (cause as Error).message)
          }
        }
      } finally {
        clearDeadline()
        abort.signal.removeEventListener('abort', clearDeadline)
        if (current() && authorized && hasBindings && at === readEpoch) {
          const delay = consecutiveFailures <= 1 ? 1500 : Math.min(12000, 1500 * Math.pow(2, consecutiveFailures - 1))
          timer = setTimeout(() => void poll(), delay)
        }
      }
    }
    reload.current = () => {
      if (current()) {
        hasBindings = true
        setRetrying(true)
        void poll()
      }
    }
    if (botId) void poll()
    return () => {
      alive = false
      epoch.current++
      readEpoch++
      clearTimeout(timer)
      controller?.abort()
      reload.current = () => {}
    }
  }, [botId, runId, identity])

  const respond = async (id: string, action: 'accept' | 'decline' | 'cancel', content?: Record<string, unknown>) => {
    const at = epoch.current
    const request = requests.find(item => item.id === id)
    if (!request) throw new Error('此输入请求已结束，请刷新后重试')
    const identity = getAccessToken()
    const response = await fetch(`/api/extensions/inputs/${encodeURIComponent(id)}/respond`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...(identity ? { Authorization: `Bearer ${identity}` } : {}) },
      body: JSON.stringify({ run_id: request.run_id, action, ...(content === undefined ? {} : { content }) }),
    })
    if (!response.ok) {
      const body = await response.json().catch(() => ({}))
      throw new Error(typeof body.detail === 'string' ? body.detail : '提交输入失败，请重试')
    }
    if (at === epoch.current && identity === getAccessToken()) {
      settled.current.add(id)
      setRequests(items => items.filter(item => item.id !== id))
      reload.current()
    }
  }

  if (!requests.length && !error) return null
  return <section className="mx-auto mb-2 w-full max-w-4xl space-y-2 px-2 sm:px-4" aria-label="外部服务待处理输入">
    {error && (
      <div className="flex items-center justify-between gap-2 rounded-lg border border-amber-200/80 dark:border-amber-900/60 bg-amber-50/80 dark:bg-amber-950/30 px-3 py-1.5 text-xs text-amber-700 dark:text-amber-300">
        <span role="status">{error}</span>
        <button
          type="button"
          onClick={() => reload.current()}
          className="shrink-0 rounded border border-amber-300/80 dark:border-amber-700 bg-white/80 dark:bg-slate-900 px-2 py-0.5 text-[11px] font-medium hover:bg-amber-100/70 dark:hover:bg-amber-900/40 cursor-pointer"
        >
          {retrying ? '重试中…' : '重试'}
        </button>
      </div>
    )}
    {requests.map(request => <McpInputCard key={request.id} request={request} onRespond={respond} />)}
  </section>
}
