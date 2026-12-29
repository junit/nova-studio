/** Visibility-aware, non-overlapping live browser status polling & manual launch hook (sandbox + local MV3 extension). */

import { useCallback, useEffect, useRef, useState } from 'react'
import type { SetStateAction } from 'react'
import { getAccessToken } from '@/lib/auth'
import { extractApiError } from '@/lib/http'
import type {
  BrowserBackendPreference,
  BrowserOpenMode,
  BrowserViewMode,
} from '@/lib/browser-live-layout'

export interface ActiveLiveBrowserState {
  session_id: string
  url: string
  title: string
  takeover_active: boolean
  idle_remaining_seconds?: number | null
}

export interface LocalBrowserConnectionInfo {
  paired: boolean
  connected: boolean
  preferredBackend: BrowserBackendPreference
  deviceLabel: string
  extensionVersion: string
  browserName: string
}

export interface LocalBrowserTaskStatus {
  connected: boolean
  active: boolean
  session_id: string
  backend: 'local'
  url: string
  title: string
  paused: boolean
  takeover_active: boolean
  borrowed?: boolean
  borrowed_tab_id?: number | null
  waiting_for_help: boolean
  action: string
  action_elapsed_ms: number
  last_error: string
  extension_version: string
  browser_name: string
}

const DEFAULT_LOCAL_INFO: LocalBrowserConnectionInfo = {
  paired: false,
  connected: false,
  preferredBackend: 'auto',
  deviceLabel: '',
  extensionVersion: '',
  browserName: '',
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
  const autoOpenedLocalSessionRef = useRef<string | null>(null)
  const [localBrowserInfo, setLocalBrowserInfo] = useState<LocalBrowserConnectionInfo>(DEFAULT_LOCAL_INFO)
  const [localTaskStatus, setLocalTaskStatus] = useState<LocalBrowserTaskStatus | null>(null)
  const localConnectedRef = useRef(false)
  localConnectedRef.current = localBrowserInfo.connected
  const hasActiveLiveBrowser = Boolean(activeLiveBrowser?.session_id)
  const hasActiveLocalTask = Boolean(localTaskStatus?.active)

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
    setLocalTaskStatus(null)
    browserViewModeRef.current = 'minimized'
    setBrowserViewModeState('minimized')
    resetLastOpenBrowserMode()
    setStartingLiveBrowser(false)
    autoOpenedBrowserSessionRef.current = null
    autoOpenedLocalSessionRef.current = null
  }, [activeBotId, resetLastOpenBrowserMode])

  useEffect(() => {
    if (!activeBotId) return
    let cancelled = false
    let timer: ReturnType<typeof setTimeout> | null = null
    let inFlight: AbortController | null = null

    const getIntervalMs = () =>
      isGenerating || hasActiveLiveBrowser || hasActiveLocalTask ? 4000 : 12000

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
      const headers = buildAuthHeaders()
      try {
        const [sandboxRes, localMeRes] = await Promise.all([
          fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/browser/live`, {
            cache: 'no-store',
            headers,
            signal: controller.signal,
          }).catch(() => null),
          fetch('/api/agent/me/local-browser', {
            cache: 'no-store',
            headers,
            signal: controller.signal,
          }).catch(() => null),
        ])
        if (cancelled) return

        if (sandboxRes?.ok) {
          const data = await sandboxRes.json()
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
            if (!localConnectedRef.current && browserViewModeRef.current !== 'minimized') {
              browserViewModeRef.current = 'minimized'
              setBrowserViewModeState('minimized')
              resetLastOpenBrowserMode()
            }
          }
        }

        let isLocalOnline = localConnectedRef.current
        if (localMeRes?.ok) {
          const meData = await localMeRes.json()
          if (cancelled) return
          const prefRaw = String(meData?.preferred_backend || 'auto')
          const pref: BrowserBackendPreference =
            prefRaw === 'local' || prefRaw === 'sandbox' ? prefRaw : 'auto'
          isLocalOnline = Boolean(meData?.connected)
          setLocalBrowserInfo({
            paired: Boolean(meData?.paired),
            connected: isLocalOnline,
            preferredBackend: pref,
            deviceLabel: String(meData?.device?.label || ''),
            extensionVersion: String(meData?.device?.extension_version || ''),
            browserName: String(meData?.device?.browser_name || ''),
          })
        }

        if (isLocalOnline) {
          const localStatusRes = await fetch(
            `/api/agent/bots/${encodeURIComponent(activeBotId)}/local-browser/status`,
            {
              cache: 'no-store',
              headers,
              signal: controller.signal,
            },
          ).catch(() => null)
          if (cancelled) return
          if (localStatusRes?.ok) {
            const st = (await localStatusRes.json()) as LocalBrowserTaskStatus
            if (cancelled) return
            setLocalTaskStatus(st)
            if (st?.active && st.session_id) {
              if (autoOpenedLocalSessionRef.current !== st.session_id) {
                autoOpenedLocalSessionRef.current = st.session_id
                browserViewModeRef.current = 'pip'
                setBrowserViewModeState('pip')
                rememberOpenMode('pip')
              }
            }
          }
        } else {
          setLocalTaskStatus((prev) => (prev ? { ...prev, connected: false } : prev))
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
  }, [
    activeBotId,
    isGenerating,
    hasActiveLiveBrowser,
    hasActiveLocalTask,
    rememberOpenMode,
    resetLastOpenBrowserMode,
  ])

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

  const startLocalBrowserTask = useCallback(
    async (opts?: {
      url?: string
      openMode?: BrowserOpenMode
    }): Promise<{ ok: boolean; error?: string }> => {
      if (!activeBotId) return { ok: false, error: '当前未选择智能体' }
      if (startingLiveBrowser) return { ok: false, error: '正在启动浏览器，请稍候' }
      setStartingLiveBrowser(true)
      try {
        const res = await fetch(
          `/api/agent/bots/${encodeURIComponent(activeBotId)}/local-browser/action`,
          {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              ...(buildAuthHeaders() || {}),
            },
            body: JSON.stringify({
              action: 'start',
              url: opts?.url || '',
            }),
          },
        )
        if (!res.ok) {
          return { ok: false, error: await extractApiError(res, '启动本机浏览器失败') }
        }
        const data = (await res.json()) as LocalBrowserTaskStatus
        setLocalTaskStatus(data)
        if (data?.session_id) {
          autoOpenedLocalSessionRef.current = data.session_id
        }
        const targetMode: BrowserOpenMode = opts?.openMode ?? lastOpenModeRef.current
        browserViewModeRef.current = targetMode
        rememberOpenMode(targetMode)
        setBrowserViewModeState(targetMode)
        return { ok: true }
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : '启动本机浏览器异常' }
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

  const syncLocalTaskStatus = useCallback((next: Partial<LocalBrowserTaskStatus> | null) => {
    if (next === null) {
      setLocalTaskStatus(null)
      return
    }
    setLocalTaskStatus((prev) => {
      if (!prev) {
        return {
          connected: Boolean(next.connected),
          active: Boolean(next.active),
          session_id: String(next.session_id || ''),
          backend: 'local',
          url: String(next.url || ''),
          title: String(next.title || ''),
          paused: Boolean(next.paused),
          takeover_active: Boolean(next.takeover_active ?? next.paused),
          borrowed: Boolean(next.borrowed),
          borrowed_tab_id: next.borrowed_tab_id ?? null,
          waiting_for_help: Boolean(next.waiting_for_help),
          action: String(next.action || ''),
          action_elapsed_ms: Number(next.action_elapsed_ms || 0),
          last_error: String(next.last_error || ''),
          extension_version: String(next.extension_version || ''),
          browser_name: String(next.browser_name || ''),
        }
      }
      return { ...prev, ...next }
    })
  }, [])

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
    localBrowserInfo,
    localTaskStatus,
    startLocalBrowserTask,
    syncLocalTaskStatus,
  }
}
