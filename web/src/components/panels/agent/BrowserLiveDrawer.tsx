import React, { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  ArrowDownLeft,
  Globe,
  Hand,
  Loader2,
  Maximize2,
  Minimize2,
  Monitor,
  PictureInPicture2,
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
  extractDisplayHost,
} from '@/lib/browser-live-layout'
import { useDocumentPictureInPicture } from '@/lib/document-pip'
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
  const [chromeHeight, setChromeHeight] = useState(86)
  const [isDragging, setIsDragging] = useState(false)
  const [isResizing, setIsResizing] = useState(false)
  const asideRef = useRef<HTMLElement | null>(null)
  const topChromeRef = useRef<HTMLDivElement | null>(null)
  const bottomChromeRef = useRef<HTMLDivElement | null>(null)
  const dragStartRef = useRef<{ mouseX: number; mouseY: number; baseX: number; baseY: number } | null>(null)
  const resizeStartRef = useRef<{ mouseX: number; mouseY: number; baseW: number } | null>(null)
  const lastTicketSessionRef = useRef<string>('')
  const onStatusSyncRef = useRef(onStatusSync)
  onStatusSyncRef.current = onStatusSync

  const isPip = mode === 'pip'
  const isInteracting = isDragging || isResizing

  const displayHost = extractDisplayHost(currentUrl)
  const displayHeading = displayHost || currentTitle || '实时浏览器'

  const {
    supported: pipSupported,
    target: pipTarget,
    opening: pipOpening,
    failed: pipFailed,
    open: openDocPip,
    close: closeDocPip,
  } = useDocumentPictureInPicture({
    active: open && sessionActive,
    title: displayHeading,
    width: 480,
    height: 380,
  })
  const inDocPip = Boolean(pipTarget)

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
  }, [mode, inDocPip])

  useEffect(() => {
    if (typeof window === 'undefined') return
    const onResize = () => setViewportSize(readViewportSize())
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  useEffect(() => {
    if (!open || inDocPip || typeof ResizeObserver === 'undefined') return
    const topEl = topChromeRef.current
    const botEl = bottomChromeRef.current
    if (!topEl && !botEl) return
    const measure = () => {
      const topH = topEl ? Math.ceil(topEl.getBoundingClientRect().height) : 0
      const botH = botEl ? Math.ceil(botEl.getBoundingClientRect().height) : 0
      const total = topH + botH
      if (total > 0) setChromeHeight(total)
    }
    measure()
    const observer = new ResizeObserver(measure)
    if (topEl) observer.observe(topEl)
    if (botEl) observer.observe(botEl)
    return () => observer.disconnect()
  }, [open, inDocPip, isPip, takeoverActive, isGenerating, error, pipFailed, confirmDestroy])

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
      if (!inDocPip && typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      timer = setTimeout(() => void pollStatus(), 3000)
    }

    const pollStatus = async () => {
      if (cancelled) return
      if (!inDocPip && typeof document !== 'undefined' && document.visibilityState === 'hidden') return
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
      if (!inDocPip && document.visibilityState === 'hidden') {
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
  }, [authHeaders, botId, inDocPip, open, sessionId])

  useEffect(() => {
    if (!open || inDocPip || mode !== 'expanded' || !onModeChange) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        onModeChange('pip')
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [open, inDocPip, mode, onModeChange])

  useEffect(() => {
    if (!isDragging || inDocPip) return
    const handleMove = (e: MouseEvent) => {
      const start = dragStartRef.current
      if (!start) return
      const dx = e.clientX - start.mouseX
      const dy = e.clientY - start.mouseY
      if (isPip) {
        const maxX = Math.max(0, window.innerWidth - 220)
        const maxY = Math.max(0, window.innerHeight - 160)
        setDragOffset({
          x: Math.max(-maxX, Math.min(16, start.baseX + dx)),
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
  }, [isDragging, isPip, inDocPip])

  useEffect(() => {
    if (!isResizing || inDocPip) return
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
  }, [isResizing, inDocPip, viewportSize.width, viewportSize.height, chromeHeight])

  const computedWidth = isPip
    ? computeBrowserPipWidth(viewportSize.width, viewportSize.height, chromeHeight)
    : computeBrowserExpandedWidth(viewportSize.width, viewportSize.height, chromeHeight, preferredWidth)

  const handleHeaderMouseDown = (e: React.MouseEvent<HTMLDivElement>) => {
    if (inDocPip || e.button !== 0) return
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
    if (isPip || inDocPip || e.button !== 0) return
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

  const handleToggleDocPip = () => {
    if (inDocPip) {
      closeDocPip()
      window.focus()
      return
    }
    void openDocPip()
  }

  const handleCollapse = () => {
    if (inDocPip) {
      closeDocPip()
    }
    onClose()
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
      closeDocPip()
      setSessionActive(false)
      setTakeoverActive(false)
      setViewerUrl('')
      setToggling(false)
      onSessionClosed?.()
    }
  }

  if (!open) return null

  const containerClass = inDocPip
    ? 'flex h-screen w-screen flex-col overflow-hidden bg-white dark:bg-slate-950'
    : isPip
    ? 'fixed right-2 bottom-2 sm:right-4 sm:bottom-4 z-50 flex flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xl dark:border-slate-700 dark:bg-slate-950'
    : 'fixed top-1/2 left-1/2 z-50 flex flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xl dark:border-slate-700 dark:bg-slate-950'

  const floatingStyle: React.CSSProperties | undefined = inDocPip
    ? undefined
    : isPip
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
    ? { label: '已结束', dot: 'bg-slate-400', text: 'text-slate-500 dark:text-slate-400' }
    : isGenerating && takeoverActive
    ? { label: '等待你操作', dot: 'bg-amber-500 animate-pulse', text: 'text-amber-700 dark:text-amber-300' }
    : takeoverActive
    ? { label: '人工操控中', dot: 'bg-amber-500', text: 'text-amber-700 dark:text-amber-300' }
    : { label: '实时同步中', dot: 'bg-emerald-500', text: 'text-emerald-700 dark:text-emerald-300' }

  const showNeedsHelpBanner = sessionActive && takeoverActive && isGenerating
  const compactToolbar = isPip || inDocPip

  const cardContent = (
    <aside
      ref={asideRef}
      data-testid="browser-live-drawer"
      aria-label="隔离浏览器实时桌面"
      className={containerClass}
      style={floatingStyle}
    >
      {/* 1. 极简顶栏：仅放图标 + 域名/标题 + 窗口形态按钮 */}
      <div ref={topChromeRef} className="shrink-0">
        <div
          onMouseDown={handleHeaderMouseDown}
          className={`flex min-h-[38px] items-center justify-between gap-2 border-b border-slate-200 bg-slate-50/90 px-3 py-1.5 select-none dark:border-slate-800 dark:bg-slate-900 ${
            inDocPip ? 'cursor-default' : isDragging ? 'cursor-grabbing' : 'cursor-grab'
          }`}
        >
          <div className="flex min-w-0 flex-1 items-center gap-2">
            <Globe className="h-4 w-4 shrink-0 text-sky-600 dark:text-sky-400" />
            <span
              className="truncate text-xs font-semibold text-slate-800 dark:text-slate-100"
              title={currentUrl || currentTitle || '隔离浏览器实时桌面'}
            >
              {displayHeading}
            </span>
            {!compactToolbar && currentTitle && displayHost && currentTitle !== displayHost && (
              <span
                className="hidden max-w-[260px] truncate text-[11px] text-slate-400 md:inline dark:text-slate-500"
                title={currentTitle}
              >
                {currentTitle}
              </span>
            )}
          </div>

          <div className="flex shrink-0 items-center gap-0.5">
            {pipSupported && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                disabled={pipOpening || (!inDocPip && !sessionActive)}
                onClick={handleToggleDocPip}
                className="h-7 px-1.5 text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200 cursor-pointer"
                title={inDocPip ? '返回页面内窗口' : '弹出系统置顶悬浮窗'}
                aria-label={inDocPip ? '返回页面内窗口' : '弹出系统置顶悬浮窗'}
              >
                {inDocPip ? (
                  <ArrowDownLeft className="h-3.5 w-3.5" />
                ) : (
                  <PictureInPicture2 className="h-3.5 w-3.5" />
                )}
              </Button>
            )}
            {!inDocPip && onModeChange && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => onModeChange(isPip ? 'expanded' : 'pip')}
                className="h-7 px-1.5 text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200 cursor-pointer"
                title={isPip ? '放大为悬浮大窗' : '切回右下角小窗'}
                aria-label={isPip ? '放大为悬浮大窗' : '切回右下角小窗'}
              >
                {isPip ? <Maximize2 className="h-3.5 w-3.5" /> : <Minimize2 className="h-3.5 w-3.5" />}
              </Button>
            )}
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={handleCollapse}
              className="h-7 px-1.5 text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200 cursor-pointer"
              title="收起面板（容器保持运行）"
              aria-label="收起实时桌面"
            >
              <X className="h-3.5 w-3.5" />
            </Button>
          </div>
        </div>

        {/* 仅当 AI 真正阻塞等待人工完成操作时显示柔和交接提示 */}
        {showNeedsHelpBanner && (
          <div className="flex items-center gap-2 border-b border-amber-200/80 bg-amber-50/90 px-3 py-1.5 text-[11px] text-amber-800 dark:border-amber-800/70 dark:bg-amber-950/50 dark:text-amber-200">
            <ShieldAlert className="h-3.5 w-3.5 shrink-0 animate-pulse" />
            <span className="truncate">
              等待你操作 — 在下方浏览器完成后，点击底部「{compactToolbar ? '交还' : '交还 AI'}」继续执行
            </span>
          </div>
        )}

        {(error || pipFailed) && (
          <div className="border-b border-rose-200 bg-rose-50 px-3 py-1.5 text-[11px] text-rose-700 dark:border-rose-900/60 dark:bg-rose-950/50 dark:text-rose-300">
            {error || '无法打开系统悬浮窗，请检查浏览器权限或重试'}
          </div>
        )}
      </div>

      {/* 2. 纯净 16:10 画面区（零左右黑边） */}
      <div
        className={
          inDocPip
            ? 'relative flex min-h-0 w-full flex-1 items-center justify-center overflow-hidden bg-slate-100 dark:bg-[#090d16]'
            : 'relative flex w-full aspect-[16/10] items-center justify-center overflow-hidden bg-slate-100 dark:bg-[#090d16]'
        }
      >
        <div
          className={
            inDocPip
              ? 'relative flex w-full max-h-full aspect-[16/10] items-center justify-center overflow-hidden'
              : 'relative flex h-full w-full items-center justify-center overflow-hidden'
          }
        >
          {!sessionActive ? (
            <div className="space-y-1.5 p-4 text-center">
              <Monitor className="mx-auto h-7 w-7 text-slate-400 dark:text-slate-600" />
              <p className="text-xs font-medium text-slate-700 dark:text-slate-300">浏览器会话已结束并销毁</p>
              {!compactToolbar && (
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
        </div>

        {!isPip && !inDocPip && (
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

      {/* 3. 安静底栏：左侧状态灯 + 文字，右侧主操作与维护按钮 */}
      <div
        ref={bottomChromeRef}
        className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-slate-200 bg-slate-50/90 px-3 py-1.5 dark:border-slate-800 dark:bg-slate-900"
      >
        <div
          className="flex min-w-0 items-center gap-1.5 text-[11px]"
          title={
            sessionActive && idleRemainingSeconds !== null
              ? `${statusMeta.label} · 空闲剩余约 ${idleRemainingSeconds} 秒后自动销毁`
              : statusMeta.label
          }
          role="status"
        >
          <span className={`h-2 w-2 shrink-0 rounded-full ${statusMeta.dot}`} />
          <span className={`truncate font-medium ${statusMeta.text}`}>{statusMeta.label}</span>
          {!compactToolbar && sessionActive && idleMinutes !== null && (
            <span className="hidden shrink-0 font-mono text-[11px] text-slate-400 sm:inline">
              · 保活 {idleMinutes}m
            </span>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={loading || toggling || !sessionActive}
            onClick={() => void handleRestartBrowser()}
            className="h-7 px-1.5 text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200 cursor-pointer"
            title="重启浏览器窗口（保留容器）"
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
            className="h-7 px-1.5 text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200 cursor-pointer"
            title="重新连接实时桌面画面"
            aria-label="重新连接实时桌面"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          </Button>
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
            <span>{compactToolbar ? (takeoverActive ? '交还' : '接管') : takeoverActive ? '交还 AI' : '接管操控'}</span>
          </Button>
          {confirmDestroy ? (
            <div className="inline-flex items-center gap-1 rounded-md border border-rose-300 bg-rose-50 px-1.5 py-0.5 dark:border-rose-800 dark:bg-rose-950/60">
              <span className="text-[10px] text-rose-700 dark:text-rose-300">确认结束？</span>
              <button
                type="button"
                disabled={toggling}
                onClick={() => void handleDestroySession()}
                className="rounded bg-rose-600 px-1.5 py-0.5 text-[10px] font-medium text-white hover:bg-rose-700 cursor-pointer disabled:opacity-50"
              >
                结束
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
              variant="outline"
              size="sm"
              disabled={!sessionId || toggling}
              onClick={() => void handleDestroySession()}
              className="h-7 border-rose-200 px-2 text-[11px] text-rose-600 hover:bg-rose-50 dark:border-rose-900/70 dark:text-rose-400 dark:hover:bg-rose-950/40 cursor-pointer"
              title="结束并销毁浏览器容器"
              aria-label="销毁浏览器容器"
            >
              <Power className="mr-1 h-3 w-3" />
              <span>结束</span>
            </Button>
          )}
        </div>
      </div>
    </aside>
  )

  return pipTarget ? createPortal(cardContent, pipTarget) : cardContent
}
