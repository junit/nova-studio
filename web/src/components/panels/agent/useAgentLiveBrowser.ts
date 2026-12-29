/** Visibility-aware, non-overlapping live browser status polling & manual launch hook (ARCH-1 + P2-1). */

import { useCallback, useEffect, useRef, useState } from 'react'
import type { SetStateAction } from 'react'
import { getAccessToken } from '@/lib/auth'
import { extractApiError } from '@/lib/http'
import type { BrowserOpenMode, BrowserViewMode } from '@/lib/browser-live-layout'

export interface ActiveLiveBrowserState {
  session_id: string
  url: string
  title: string
  takeover_active: boolean
  idle_remaining_seconds?: number | null
}

function buildAuthHeaders(): Record<string, string> | undefined {
  const token = getAccessToken()
  return token ? { Authorization: `Bearer ${token}` } : undefined
}

export function useAgentLiveBrowser({
  activeBotId,
  isGenerating,
}: {
  activeBotId: string
  isGenerating: boolean
}) {
  const [activeLiveBrowser, setActiveLiveBrowser] = useState<ActiveLiveBrowserState | null>(null)
  const [liveBrowserSessionId, setLiveBrowserSessionId] = useState<string | null>(null)
  const [browserViewMode, setBrowserViewModeState] = useState<BrowserViewMode>('minimized')
  const [lastOpenBrowserMode, setLastOpenBrowserMode] = useState<BrowserOpenMode>('pip')
  const browserViewModeRef = useRef<BrowserViewMode>('minimized')
  const lastOpenModeRef = useRef<BrowserOpenMode>('pip')
  const [startingLiveBrowser, setStartingLiveBrowser] = useState(false)
  const autoOpenedBrowserSessionRef = useRef<string | null>(null)
  const hasActiveLiveBrowser = Boolean(activeLiveBrowser?.session_id)

  const rememberOpenMode = useCallback((mode: BrowserOpenMode) => {
    lastOpenModeRef.current = mode
    setLastOpenBrowserMode(mode)
  }, [])

  const resetLastOpenBrowserMode = useCallback(() => {
    lastOpenModeRef.current = 'pip'
    setLastOpenBrowserMode('pip')
  }, [])

  const setBrowserViewMode = useCallback(
    (action: SetStateAction<BrowserViewMode>) => {
      const next = typeof action === 'function' ? action(browserViewModeRef.current) : action
      browserViewModeRef.current = next
      setBrowserViewModeState(next)
      if (next === 'pip' || next === 'expanded') {
        rememberOpenMode(next)
      }
    },
    [rememberOpenMode],
  )

  useEffect(() => {
    setActiveLiveBrowser(null)
    setLiveBrowserSessionId(null)
    browserViewModeRef.current = 'minimized'
    setBrowserViewModeState('minimized')
    resetLastOpenBrowserMode()
    setStartingLiveBrowser(false)
    autoOpenedBrowserSessionRef.current = null
  }, [activeBotId, resetLastOpenBrowserMode])

  useEffect(() => {
    if (!activeBotId) return
    let cancelled = false
    let timer: ReturnType<typeof setTimeout> | null = null
    let inFlight: AbortController | null = null

    const getIntervalMs = () => (isGenerating || hasActiveLiveBrowser ? 4000 : 12000)

    const clearTimer = () => {
      if (timer !== null) {
        clearTimeout(timer)
        timer = null
      }
    }

    const scheduleNext = () => {
      clearTimer()
      if (cancelled) return
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      timer = setTimeout(() => {
        void checkLive()
      }, getIntervalMs())
    }

    const checkLive = async () => {
      if (cancelled || inFlight) return
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      const controller = new AbortController()
      inFlight = controller
      try {
        const res = await fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/browser/live`, {
          cache: 'no-store',
          headers: buildAuthHeaders(),
          signal: controller.signal,
        })
        if (!res.ok || cancelled) return
        const data = await res.json()
        if (cancelled) return
        if (data?.active && data?.session_id) {
          const sid = String(data.session_id)
          const idleSec =
            typeof data.idle_remaining_seconds === 'number' && Number.isFinite(data.idle_remaining_seconds)
              ? Math.max(0, Math.round(data.idle_remaining_seconds))
              : null
          setActiveLiveBrowser({
            session_id: sid,
            url: String(data.url || ''),
            title: String(data.title || ''),
            takeover_active: Boolean(data.takeover_active),
            idle_remaining_seconds: idleSec,
          })
          if (autoOpenedBrowserSessionRef.current !== sid) {
            autoOpenedBrowserSessionRef.current = sid
            setLiveBrowserSessionId(sid)
            browserViewModeRef.current = 'pip'
            setBrowserViewModeState('pip')
            rememberOpenMode('pip')
          }
        } else {
          setActiveLiveBrowser(null)
          setLiveBrowserSessionId(null)
          browserViewModeRef.current = 'minimized'
          setBrowserViewModeState('minimized')
          resetLastOpenBrowserMode()
        }
      } catch {
        // Ignore transient network errors or aborts when checking live browser session.
      } finally {
        if (inFlight === controller) {
          inFlight = null
        }
        scheduleNext()
      }
    }

    const onVisibilityChange = () => {
      if (cancelled) return
      if (document.visibilityState === 'hidden') {
        clearTimer()
      } else {
        void checkLive()
      }
    }

    void checkLive()
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibilityChange)
    }

    return () => {
      cancelled = true
      clearTimer()
      inFlight?.abort()
      inFlight = null
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibilityChange)
      }
    }
  }, [activeBotId, isGenerating, hasActiveLiveBrowser, rememberOpenMode, resetLastOpenBrowserMode])

  const startLiveBrowser = useCallback(
    async (opts?: {
      url?: string
      takeover?: boolean
      openMode?: BrowserOpenMode
    }): Promise<{ ok: boolean; error?: string }> => {
      if (!activeBotId) return { ok: false, error: '当前未选择智能体' }
      if (startingLiveBrowser) return { ok: false, error: '正在启动浏览器，请稍候' }
      setStartingLiveBrowser(true)
      try {
        const res = await fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/browser/live/start`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            ...(buildAuthHeaders() || {}),
          },
          body: JSON.stringify({
            url: opts?.url || '',
            takeover: opts?.takeover ?? true,
          }),
        })
        if (!res.ok) {
          return { ok: false, error: await extractApiError(res, '启动隔离浏览器失败') }
        }
        const data = await res.json()
        const sid = String(data?.session_id || '')
        if (!sid) {
          return { ok: false, error: '服务端未返回有效浏览器会话 ID' }
        }
        const idleSec =
          typeof data.idle_remaining_seconds === 'number' && Number.isFinite(data.idle_remaining_seconds)
            ? Math.max(0, Math.round(data.idle_remaining_seconds))
            : null
        autoOpenedBrowserSessionRef.current = sid
        setActiveLiveBrowser({
          session_id: sid,
          url: String(data.url || ''),
          title: String(data.title || ''),
          takeover_active: Boolean(data.takeover_active),
          idle_remaining_seconds: idleSec,
        })
        setLiveBrowserSessionId(sid)
        const targetMode: BrowserOpenMode = opts?.openMode ?? lastOpenModeRef.current
        browserViewModeRef.current = targetMode
        rememberOpenMode(targetMode)
        setBrowserViewModeState(targetMode)
        return { ok: true }
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : '启动隔离浏览器异常' }
      } finally {
        setStartingLiveBrowser(false)
      }
    },
    [activeBotId, rememberOpenMode, startingLiveBrowser],
  )

  const syncLiveBrowserStatus = useCallback(
    (patch: Partial<Pick<ActiveLiveBrowserState, 'url' | 'title' | 'takeover_active' | 'idle_remaining_seconds'>>) => {
      setActiveLiveBrowser((prev) => {
        if (!prev) return prev
        return {
          ...prev,
          ...(patch.url !== undefined ? { url: patch.url } : {}),
          ...(patch.title !== undefined ? { title: patch.title } : {}),
          ...(patch.takeover_active !== undefined ? { takeover_active: patch.takeover_active } : {}),
          ...(patch.idle_remaining_seconds !== undefined
            ? { idle_remaining_seconds: patch.idle_remaining_seconds }
            : {}),
        }
      })
    },
    [],
  )

  const handleCloseLiveBrowserBar = useCallback(async () => {
    if (!activeBotId || !activeLiveBrowser?.session_id) return
    const sid = activeLiveBrowser.session_id
    try {
      await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/browser/live/${encodeURIComponent(sid)}`,
        {
          method: 'DELETE',
          headers: buildAuthHeaders(),
        },
      )
    } catch {
      // Best-effort cleanup
    } finally {
      setActiveLiveBrowser(null)
      setLiveBrowserSessionId(null)
      browserViewModeRef.current = 'minimized'
      setBrowserViewModeState('minimized')
      resetLastOpenBrowserMode()
    }
  }, [activeBotId, activeLiveBrowser?.session_id, resetLastOpenBrowserMode])

  return {
    activeLiveBrowser,
    setActiveLiveBrowser,
    liveBrowserSessionId,
    setLiveBrowserSessionId,
    browserViewMode,
    setBrowserViewMode,
    lastOpenBrowserMode,
    resetLastOpenBrowserMode,
    hasActiveLiveBrowser,
    startingLiveBrowser,
    startLiveBrowser,
    syncLiveBrowserStatus,
    handleCloseLiveBrowserBar,
  }
}
