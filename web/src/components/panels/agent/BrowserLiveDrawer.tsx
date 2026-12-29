import React, { useCallback, useEffect, useRef, useState } from 'react'
import {
  Globe,
  Hand,
  Loader2,
  Maximize2,
  Minimize2,
  Monitor,
  Play,
  Power,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { getAccessToken } from '@/lib/auth'
import {
  computeBrowserExpandedWidth,
  computeBrowserPipWidth,
  computeBrowserResizedWidth,
} from '@/lib/browser-live-layout'
import { extractApiError } from '@/lib/http'

export interface BrowserLiveStatusSync {
  url?: string
  title?: string
  takeover_active?: boolean
  idle_remaining_seconds?: number | null
}

export interface BrowserLiveDrawerProps {
  open: boolean
  mode?: 'pip' | 'expanded'
  onModeChange?: (mode: 'pip' | 'expanded') => void
  onClose: () => void
  botId: string
  sessionId: string
  isGenerating?: boolean
  onStatusSync?: (status: BrowserLiveStatusSync) => void
  onSessionClosed?: () => void
}

function isSafeLiveViewerUrl(url: string): boolean {
  const trimmed = String(url || '').trim()
  return trimmed.startsWith('/api/') && !trimmed.startsWith('//')
}

function readViewportSize(): { width: number; height: number } {
  if (typeof window === 'undefined') return { width: 1280, height: 800 }
  return { width: window.innerWidth, height: window.innerHeight }
}

export const BrowserLiveDrawer: React.FC<BrowserLiveDrawerProps> = ({
  open,
  mode = 'expanded',
  onModeChange,
  onClose,
  botId,
  sessionId,
  isGenerating = false,
  onStatusSync,
  onSessionClosed,
}) => {
  const [viewerUrl, setViewerUrl] = useState('')
  const [currentUrl, setCurrentUrl] = useState('')
  const [currentTitle, setCurrentTitle] = useState('')
  const [takeoverActive, setTakeoverActive] = useState(false)
  const [idleRemainingSeconds, setIdleRemainingSeconds] = useState<number | null>(null)
  const [sessionActive, setSessionActive] = useState(true)
  const [loading, setLoading] = useState(false)
  const [toggling, setToggling] = useState(false)
  const [confirmDestroy, setConfirmDestroy] = useState(false)
  const [error, setError] = useState('')
  const [iframeKey, setIframeKey] = useState(0)
  const [dragOffset, setDragOffset] = useState<{ x: number; y: number }>({ x: 0, y: 0 })
  const [preferredWidth, setPreferredWidth] = useState<number | null>(null)
  const [viewportSize, setViewportSize] = useState<{ width: number; height: number }>(readViewportSize)
  const [chromeHeight, setChromeHeight] = useState(46)
  const [isDragging, setIsDragging] = useState(false)
  const [isResizing, setIsResizing] = useState(false)
  const asideRef = useRef<HTMLElement | null>(null)
  const chromeRef = useRef<HTMLDivElement | null>(null)
  const dragStartRef = useRef<{ mouseX: number; mouseY: number; baseX: number; baseY: number } | null>(null)
  const resizeStartRef = useRef<{ mouseX: number; mouseY: number; baseW: number } | null>(null)
  const lastTicketSessionRef = useRef<string>('')
  const onStatusSyncRef = useRef(onStatusSync)
  onStatusSyncRef.current = onStatusSync

  const isPip = mode === 'pip'
  const isInteracting = isDragging || isResizing

  const authHeaders = useCallback(() => {
    const token = getAccessToken()
    return token ? { Authorization: `Bearer ${token}` } : undefined
  }, [])

  const loadTicket = useCallback(async () => {
    if (!open || !botId || !sessionId) return
    setLoading(true)
    setError('')
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/browser/live/${encodeURIComponent(sessionId)}/ticket`,
        {
          method: 'POST',
          headers: authHeaders(),
        },
      )
      if (!res.ok) {
        if (res.status === 404) {
          setSessionActive(false)
          setViewerUrl('')
          return
        }
        throw new Error(await extractApiError(res, '无法获取浏览器桌面连接凭证'))
      }
      const data = await res.json()
      lastTicketSessionRef.current = `${botId}:${sessionId}`
      setSessionActive(true)
      setViewerUrl(String(data.viewer_url || ''))
      const nextTakeover = Boolean(data.takeover_active)
      const nextUrl = data.url ? String(data.url) : ''
      const nextTitle = data.title ? String(data.title) : ''
      setTakeoverActive(nextTakeover)
      if (nextUrl) setCurrentUrl(nextUrl)
      if (nextTitle) setCurrentTitle(nextTitle)
      onStatusSyncRef.current?.({
        url: nextUrl || undefined,
        title: nextTitle || undefined,
        takeover_active: nextTakeover,
      })
      setIframeKey((k) => k + 1)
    } catch (err) {
      setError(err instanceof Error ? err.message : '连接浏览器桌面失败')
    } finally {
      setLoading(false)
    }
  }, [authHeaders, botId, open, sessionId])

  useEffect(() => {
    if (!open || !botId || !sessionId) return
    const key = `${botId}:${sessionId}`
    if (lastTicketSessionRef.current !== key) {
      void loadTicket()
    }
  }, [open, botId, sessionId, loadTicket])

  useEffect(() => {
    if (!open) {
      lastTicketSessionRef.current = ''
      setDragOffset({ x: 0, y: 0 })
      setConfirmDestroy(false)
    }
  }, [open])

  useEffect(() => {
    setDragOffset({ x: 0, y: 0 })
    setConfirmDestroy(false)
  }, [mode])

  useEffect(() => {
    if (typeof window === 'undefined') return
    const onResize = () => setViewportSize(readViewportSize())
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  useEffect(() => {
    if (!open || !chromeRef.current || typeof ResizeObserver === 'undefined') return
    const el = chromeRef.current
    const measure = () => {
      const next = Math.ceil(el.getBoundingClientRect().height)
      if (next > 0) setChromeHeight(next)
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(el)
    return () => observer.disconnect()
  }, [open, isPip, takeoverActive, isGenerating, error])

  useEffect(() => {
    if (!open || !botId || !sessionId) return
    let cancelled = false
    let timer: ReturnType<typeof setTimeout> | null = null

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
      timer = setTimeout(() => void pollStatus(), 3000)
    }

    const pollStatus = async () => {
      if (cancelled) return
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      try {
        const res = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/browser/live`, {
          cache: 'no-store',
          headers: authHeaders(),
        })
        if (!res.ok || cancelled) return
        const data = await res.json()
        if (cancelled) return
        if (!data.active || (data.session_id && data.session_id !== sessionId)) {
          setSessionActive(false)
          setTakeoverActive(false)
          setIdleRemainingSeconds(null)
          return
        }
        const nextTakeover = Boolean(data.takeover_active)
        const nextUrl = data.url ? String(data.url) : ''
        const nextTitle = data.title ? String(data.title) : ''
        const nextIdle =
          typeof data.idle_remaining_seconds === 'number' && Number.isFinite(data.idle_remaining_seconds)
            ? Math.max(0, Math.round(data.idle_remaining_seconds))
            : null
        setSessionActive(true)
        setTakeoverActive(nextTakeover)
        setIdleRemainingSeconds(nextIdle)
        if (nextUrl) setCurrentUrl(nextUrl)
        if (nextTitle) setCurrentTitle(nextTitle)
        onStatusSyncRef.current?.({
          url: nextUrl || undefined,
          title: nextTitle || undefined,
          takeover_active: nextTakeover,
          idle_remaining_seconds: nextIdle,
        })
      } catch {
        // Ignore transient poll errors while viewer stays connected.
      } finally {
        scheduleNext()
      }
    }

    const onVisibilityChange = () => {
      if (cancelled) return
      if (document.visibilityState === 'hidden') {
        clearTimer()
      } else {
        void pollStatus()
      }
    }

    void pollStatus()
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibilityChange)
    }
    return () => {
      cancelled = true
      clearTimer()
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibilityChange)
      }
    }
  }, [authHeaders, botId, open, sessionId])

  useEffect(() => {
    if (!open || mode !== 'expanded' || !onModeChange) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        onModeChange('pip')
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [open, mode, onModeChange])

  useEffect(() => {
    if (!isDragging) return
    const handleMove = (e: MouseEvent) => {
      const start = dragStartRef.current
      if (!start) return
      const dx = e.clientX - start.mouseX
      const dy = e.clientY - start.mouseY
      if (isPip) {
        const maxX = Math.max(0, window.innerWidth - 220)
        const maxY = Math.max(0, window.innerHeight - 160)
        setDragOffset({
          x: Math.max(-maxX, Math.min(24, start.baseX + dx)),
          y: Math.max(-maxY, Math.min(72, start.baseY + dy)),
        })
      } else {
        const maxX = Math.max(120, Math.floor(window.innerWidth * 0.45))
        const maxY = Math.max(80, Math.floor(window.innerHeight * 0.4))
        setDragOffset({
          x: Math.max(-maxX, Math.min(maxX, start.baseX + dx)),
          y: Math.max(-maxY, Math.min(maxY, start.baseY + dy)),
        })
      }
    }
    const handleUp = () => {
      setIsDragging(false)
      dragStartRef.current = null
    }
    window.addEventListener('mousemove', handleMove)
    window.addEventListener('mouseup', handleUp)
    return () => {
      window.removeEventListener('mousemove', handleMove)
      window.removeEventListener('mouseup', handleUp)
    }
  }, [isDragging, isPip])

  useEffect(() => {
    if (!isResizing) return
    const handleMove = (e: MouseEvent) => {
      const start = resizeStartRef.current
      if (!start) return
      const nextW = computeBrowserResizedWidth(
        start.baseW,
        e.clientX - start.mouseX,
        e.clientY - start.mouseY,
        viewportSize.width,
        viewportSize.height,
        chromeHeight,
      )
      setPreferredWidth(nextW)
    }
    const handleUp = () => {
      setIsResizing(false)
      resizeStartRef.current = null
    }
    window.addEventListener('mousemove', handleMove)
    window.addEventListener('mouseup', handleUp)
    return () => {
      window.removeEventListener('mousemove', handleMove)
      window.removeEventListener('mouseup', handleUp)
    }
  }, [isResizing, viewportSize.width, viewportSize.height, chromeHeight])

  const computedWidth = isPip
    ? computeBrowserPipWidth(viewportSize.width, viewportSize.height, chromeHeight)
    : computeBrowserExpandedWidth(viewportSize.width, viewportSize.height, chromeHeight, preferredWidth)

  const handleHeaderMouseDown = (e: React.MouseEvent<HTMLDivElement>) => {
    if (e.button !== 0) return
    const target = e.target as HTMLElement | null
    if (target && target.closest('button, a, input, select, textarea')) return
    e.preventDefault()
    dragStartRef.current = {
      mouseX: e.clientX,
      mouseY: e.clientY,
      baseX: dragOffset.x,
      baseY: dragOffset.y,
    }
    setIsDragging(true)
  }

  const handleResizeMouseDown = (e: React.MouseEvent<HTMLDivElement>) => {
    if (isPip || e.button !== 0) return
    e.preventDefault()
    e.stopPropagation()
    const rect = asideRef.current?.getBoundingClientRect()
    resizeStartRef.current = {
      mouseX: e.clientX,
      mouseY: e.clientY,
      baseW: rect ? rect.width : computedWidth,
    }
    setIsResizing(true)
  }

  const handleToggleTakeover = async () => {
    if (!botId || !sessionId || !sessionActive || toggling) return
    setToggling(true)
    setError('')
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/browser/live/${encodeURIComponent(sessionId)}/takeover`,
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            ...(authHeaders() || {}),
          },
          body: JSON.stringify({ active: !takeoverActive }),
        },
      )
      if (!res.ok) {
        throw new Error(await extractApiError(res, '切换接管状态失败'))
      }
      const data = await res.json()
      const nextTakeover = Boolean(data.takeover_active)
      setTakeoverActive(nextTakeover)
      onStatusSyncRef.current?.({ takeover_active: nextTakeover })
    } catch (err) {
      setError(err instanceof Error ? err.message : '切换接管状态失败')
    } finally {
      setToggling(false)
    }
  }

  const handleRestartBrowser = async () => {
    if (!botId || !sessionId || !sessionActive || toggling) return
    setToggling(true)
    setError('')
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/browser/live/${encodeURIComponent(sessionId)}/restart`,
        {
          method: 'POST',
          headers: authHeaders(),
        },
      )
      if (!res.ok) {
        throw new Error(await extractApiError(res, '重启浏览器窗口失败'))
      }
      if (!viewerUrl) {
        await loadTicket()
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '重启浏览器窗口失败')
    } finally {
      setToggling(false)
    }
  }

  const handleDestroySession = async () => {
    if (!botId || !sessionId || toggling) return
    if (!confirmDestroy) {
      setConfirmDestroy(true)
      return
    }
    setConfirmDestroy(false)
    setToggling(true)
    setError('')
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/browser/live/${encodeURIComponent(sessionId)}`,
        {
          method: 'DELETE',
          headers: authHeaders(),
        },
      )
      if (!res.ok && res.status !== 404) {
        throw new Error(await extractApiError(res, '销毁浏览器容器失败'))
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '销毁浏览器容器失败')
    } finally {
      setSessionActive(false)
      setTakeoverActive(false)
      setViewerUrl('')
      setToggling(false)
      onSessionClosed?.()
    }
  }

  if (!open) return null

  const containerClass = isPip
    ? 'fixed right-2 bottom-2 sm:right-4 sm:bottom-4 z-50 flex flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xl dark:border-slate-700 dark:bg-slate-950'
    : 'fixed top-1/2 left-1/2 z-50 flex flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xl dark:border-slate-700 dark:bg-slate-950'

  const floatingStyle: React.CSSProperties = isPip
    ? {
        width: `${computedWidth}px`,
        ...(dragOffset.x !== 0 || dragOffset.y !== 0
          ? { transform: `translate(${dragOffset.x}px, ${dragOffset.y}px)` }
          : undefined),
      }
    : {
        width: `${computedWidth}px`,
        transform: `translate(calc(-50% + ${dragOffset.x}px), calc(-50% + ${dragOffset.y}px))`,
      }

  const idleMinutes =
    idleRemainingSeconds !== null ? Math.max(0, Math.ceil(idleRemainingSeconds / 60)) : null

  const statusMeta = !sessionActive
    ? { label: '已结束', dot: 'bg-slate-400', text: 'text-slate-600 dark:text-slate-400' }
    : takeoverActive
    ? { label: '人工操控', dot: 'bg-amber-500 animate-pulse', text: 'text-amber-700 dark:text-amber-300' }
    : { label: '只读观看', dot: 'bg-emerald-500', text: 'text-emerald-700 dark:text-emerald-300' }

  const inlineMeta = currentTitle
    ? currentUrl
      ? `${currentTitle} · ${currentUrl}`
      : currentTitle
    : currentUrl

  return (
    <aside
      ref={asideRef}
      data-testid="browser-live-drawer"
      aria-label="隔离浏览器实时桌面"
      className={containerClass}
      style={floatingStyle}
    >
      <div ref={chromeRef} className="shrink-0">
        {/* 统一标题栏（样式与沙箱终端完全对齐，支持拖拽移动） */}
        <div
          onMouseDown={handleHeaderMouseDown}
          className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 bg-slate-50 px-3 py-2 dark:border-slate-800 dark:bg-slate-900 cursor-move select-none"
        >
          <div className="flex min-w-0 flex-1 items-center gap-2">
            <Globe className="h-4 w-4 shrink-0 text-sky-600 dark:text-sky-400" />
            <span className="truncate text-xs font-semibold text-slate-800 dark:text-slate-100">
              {isPip ? (currentTitle || '实时浏览器') : '实时浏览器'}
            </span>
            <span
              className={`inline-flex shrink-0 items-center gap-1 rounded-full border border-slate-200 bg-white px-2 py-0.5 text-[10px] font-medium dark:border-slate-700 dark:bg-slate-800 ${statusMeta.text}`}
            >
              <span className={`h-1.5 w-1.5 rounded-full ${statusMeta.dot}`} />
              {statusMeta.label}
            </span>
            {!isPip && sessionActive && idleMinutes !== null && (
              <span
                className="hidden shrink-0 rounded bg-slate-200/80 px-1.5 py-0.5 font-mono text-[10px] text-slate-600 sm:inline dark:bg-slate-800 dark:text-slate-300"
                title={`空闲剩余约 ${idleRemainingSeconds} 秒后自动销毁`}
              >
                保活 {idleMinutes}m
              </span>
            )}
            {!isPip && inlineMeta && (
              <span
                className="hidden max-w-[260px] truncate font-mono text-[11px] text-slate-500 lg:inline-block dark:text-slate-400"
                title={currentUrl || currentTitle}
              >
                {inlineMeta}
              </span>
            )}
          </div>

          <div className="flex shrink-0 flex-wrap items-center gap-1">
            <Button
              type="button"
              size="sm"
              variant={takeoverActive ? 'default' : 'outline'}
              disabled={!sessionActive || toggling}
              onClick={() => void handleToggleTakeover()}
              className={`h-7 px-2 text-[11px] cursor-pointer ${
                takeoverActive
                  ? 'bg-emerald-600 text-white hover:bg-emerald-500'
                  : 'border-amber-300 text-amber-700 hover:bg-amber-50 dark:border-amber-700 dark:text-amber-300 dark:hover:bg-amber-950/40'
              }`}
              title={takeoverActive ? '交还 AI 继续操控' : '接管浏览器操控'}
            >
              {toggling ? (
                <Loader2 className="mr-1 h-3 w-3 animate-spin" />
              ) : takeoverActive ? (
                <Play className="mr-1 h-3 w-3" />
              ) : (
                <Hand className="mr-1 h-3 w-3" />
              )}
              <span>{isPip ? (takeoverActive ? '交还' : '接管') : takeoverActive ? '交还 AI' : '接管操控'}</span>
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={loading || toggling || !sessionActive}
              onClick={() => void handleRestartBrowser()}
              className="h-7 px-1.5 text-slate-600 dark:text-slate-300 cursor-pointer"
              title="重启浏览器窗口（保留容器与 VNC 连接）"
              aria-label="重启浏览器窗口"
            >
              <RotateCcw className={`h-3.5 w-3.5 ${toggling ? 'animate-spin' : ''}`} />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={loading || !sessionActive}
              onClick={() => void loadTicket()}
              className="h-7 px-1.5 text-slate-600 dark:text-slate-300 cursor-pointer"
              title="重新连接实时桌面画面"
              aria-label="重新连接实时桌面"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            </Button>
            {confirmDestroy ? (
              <div className="inline-flex items-center gap-1 rounded-md border border-rose-300 bg-rose-50 px-1.5 py-0.5 dark:border-rose-800 dark:bg-rose-950/60">
                <span className="text-[10px] text-rose-700 dark:text-rose-300">确认销毁？</span>
                <button
                  type="button"
                  disabled={toggling}
                  onClick={() => void handleDestroySession()}
                  className="rounded bg-rose-600 px-1.5 py-0.5 text-[10px] font-medium text-white hover:bg-rose-700 cursor-pointer disabled:opacity-50"
                >
                  销毁
                </button>
                <button
                  type="button"
                  onClick={() => setConfirmDestroy(false)}
                  className="rounded px-1 py-0.5 text-[10px] text-slate-600 hover:bg-slate-200/70 dark:text-slate-300 dark:hover:bg-slate-800 cursor-pointer"
                >
                  取消
                </button>
              </div>
            ) : (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                disabled={!sessionId || toggling}
                onClick={() => void handleDestroySession()}
                className="h-7 px-1.5 text-rose-600 hover:text-rose-700 dark:text-rose-400 cursor-pointer"
                title="立即关闭并销毁浏览器容器"
                aria-label="销毁浏览器容器"
              >
                <Power className="h-3.5 w-3.5" />
              </Button>
            )}
            {onModeChange && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => onModeChange(isPip ? 'expanded' : 'pip')}
                className="h-7 px-1.5 text-slate-600 dark:text-slate-300 cursor-pointer"
                title={isPip ? '放大为悬浮大窗' : '切回悬浮小窗'}
                aria-label={isPip ? '放大为悬浮大窗' : '切回悬浮小窗'}
              >
                {isPip ? <Maximize2 className="h-3.5 w-3.5" /> : <Minimize2 className="h-3.5 w-3.5" />}
              </Button>
            )}
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={onClose}
              className="h-7 px-1.5 text-slate-600 dark:text-slate-300 cursor-pointer"
              title="收起面板（容器保持运行）"
              aria-label="收起实时桌面"
            >
              <X className="h-3.5 w-3.5" />
            </Button>
          </div>
        </div>

        {/* 接管提示横幅（仅悬浮大窗模式显示） */}
        {!isPip && sessionActive && takeoverActive && (
          <div
            className={`flex flex-wrap items-center justify-between gap-2 border-b px-3 py-1.5 text-[11px] ${
              isGenerating
                ? 'border-amber-300 bg-amber-100/90 text-amber-900 dark:border-amber-700 dark:bg-amber-950/60 dark:text-amber-200'
                : 'border-amber-200/80 bg-amber-50 text-amber-800 dark:border-amber-800/70 dark:bg-amber-950/40 dark:text-amber-300'
            }`}
          >
            <div className="flex min-w-0 items-center gap-2">
              <ShieldAlert className={`h-3.5 w-3.5 shrink-0 ${isGenerating ? 'animate-pulse' : ''}`} />
              <span>
                {isGenerating
                  ? 'AI 正在等待你交还操控 — 完成后点击「交还 AI」继续执行'
                  : '当前为人工操控状态（可直接在浏览器中操作）；如需让 AI 接手请点击「交还 AI」'}
              </span>
            </div>
            {isGenerating && (
              <Button
                type="button"
                size="sm"
                disabled={toggling}
                onClick={() => void handleToggleTakeover()}
                className="h-6 shrink-0 bg-emerald-600 px-2 text-[10px] font-medium text-white hover:bg-emerald-500 cursor-pointer"
              >
                交还 AI
              </Button>
            )}
          </div>
        )}

        {error && (
          <div className="border-b border-rose-200 bg-rose-50 px-3 py-1.5 text-[11px] text-rose-700 dark:border-rose-900/60 dark:bg-rose-950/50 dark:text-rose-300">
            {error}
          </div>
        )}
      </div>

      {/* 主画面区域：严格锁定 16:10（匹配容器 1280×800 Xvfb），消除左右黑边 */}
      <div className="relative flex w-full aspect-[16/10] items-center justify-center overflow-hidden bg-slate-100 dark:bg-[#090d16]">
        {!sessionActive ? (
          <div className="space-y-1.5 p-4 text-center">
            <Monitor className="mx-auto h-7 w-7 text-slate-400 dark:text-slate-600" />
            <p className="text-xs font-medium text-slate-700 dark:text-slate-300">浏览器会话已结束并销毁</p>
            {!isPip && (
              <p className="text-[11px] text-slate-500">如需回顾页面可查看对话中的静态截图。</p>
            )}
          </div>
        ) : loading && !viewerUrl ? (
          <div className="flex items-center gap-2 text-xs text-slate-600 dark:text-slate-300">
            <Loader2 className="h-4 w-4 animate-spin text-sky-500 dark:text-sky-400" />
            <span>正在连接实时桌面…</span>
          </div>
        ) : viewerUrl && isSafeLiveViewerUrl(viewerUrl) ? (
          <iframe
            key={`${sessionId}-${iframeKey}`}
            src={viewerUrl}
            sandbox="allow-scripts"
            title="隔离浏览器实时桌面"
            className={`block h-full w-full border-0 bg-transparent ${isInteracting ? 'pointer-events-none' : ''}`}
          />
        ) : null}

        {!isPip && (
          <div
            onMouseDown={handleResizeMouseDown}
            title="拖拽等比调整悬浮大窗尺寸"
            aria-label="调整浏览器窗口尺寸"
            className="absolute right-0 bottom-0 z-20 flex h-4 w-4 cursor-nwse-resize items-end justify-end p-0.5 select-none"
          >
            <span className="h-2.5 w-2.5 rounded-br-xs border-r-2 border-b-2 border-slate-400/70" />
          </div>
        )}
      </div>
    </aside>
  )
}
