import React, { useCallback, useEffect, useRef, useState } from 'react'
import {
  Hand,
  Loader2,
  Maximize2,
  Minus,
  Monitor,
  PictureInPicture2,
  Play,
  Power,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { getAccessToken } from '@/lib/auth'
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

const DEFAULT_EXPANDED_WIDTH = 1100
const DEFAULT_EXPANDED_HEIGHT = 760
const MIN_EXPANDED_WIDTH = 640
const MIN_EXPANDED_HEIGHT = 440

function isSafeLiveViewerUrl(url: string): boolean {
  const trimmed = String(url || '').trim()
  return trimmed.startsWith('/api/') && !trimmed.startsWith('//')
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
  const [error, setError] = useState('')
  const [iframeKey, setIframeKey] = useState(0)
  const [dragOffset, setDragOffset] = useState<{ x: number; y: number }>({ x: 0, y: 0 })
  const [expandedSize, setExpandedSize] = useState<{ width: number; height: number } | null>(null)
  const [isDragging, setIsDragging] = useState(false)
  const [isResizing, setIsResizing] = useState(false)
  const asideRef = useRef<HTMLElement | null>(null)
  const dragStartRef = useRef<{ mouseX: number; mouseY: number; baseX: number; baseY: number } | null>(null)
  const resizeStartRef = useRef<{ mouseX: number; mouseY: number; baseW: number; baseH: number } | null>(null)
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
    }
  }, [open])

  useEffect(() => {
    setDragOffset({ x: 0, y: 0 })
  }, [mode])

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
      const maxW = Math.max(MIN_EXPANDED_WIDTH, Math.floor(window.innerWidth * 0.96))
      const maxH = Math.max(MIN_EXPANDED_HEIGHT, Math.floor(window.innerHeight * 0.92))
      const nextW = Math.max(MIN_EXPANDED_WIDTH, Math.min(maxW, start.baseW + (e.clientX - start.mouseX)))
      const nextH = Math.max(MIN_EXPANDED_HEIGHT, Math.min(maxH, start.baseH + (e.clientY - start.mouseY)))
      setExpandedSize({ width: nextW, height: nextH })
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
  }, [isResizing])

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
      baseW: rect ? rect.width : expandedSize?.width ?? Math.min(window.innerWidth * 0.9, DEFAULT_EXPANDED_WIDTH),
      baseH: rect ? rect.height : expandedSize?.height ?? Math.min(window.innerHeight * 0.82, DEFAULT_EXPANDED_HEIGHT),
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
    ? 'fixed bottom-24 right-5 z-50 w-[min(92vw,420px)] h-[min(45vh,300px)] rounded-2xl border border-slate-200/90 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-2xl flex flex-col overflow-hidden'
    : 'fixed top-1/2 left-1/2 z-50 w-[min(90vw,1100px)] h-[min(82vh,760px)] max-w-[96vw] max-h-[92vh] rounded-2xl border border-slate-200/90 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-2xl flex flex-col overflow-hidden'

  const floatingStyle: React.CSSProperties = isPip
    ? {
        ...(dragOffset.x !== 0 || dragOffset.y !== 0
          ? { transform: `translate(${dragOffset.x}px, ${dragOffset.y}px)` }
          : undefined),
      }
    : {
        width: expandedSize ? `${expandedSize.width}px` : undefined,
        height: expandedSize ? `${expandedSize.height}px` : undefined,
        transform: `translate(calc(-50% + ${dragOffset.x}px), calc(-50% + ${dragOffset.y}px))`,
      }

  const idleMinutes =
    idleRemainingSeconds !== null ? Math.max(0, Math.ceil(idleRemainingSeconds / 60)) : null

  return (
    <aside
      ref={asideRef}
      aria-label="隔离浏览器实时桌面"
      className={containerClass}
      style={floatingStyle}
    >
      {/* 顶部控制条（小窗与悬浮大窗均可拖拽移动，右侧按钮顺序完全统一） */}
      <div
        onMouseDown={handleHeaderMouseDown}
        className={`flex items-center justify-between gap-2 border-b border-slate-200 dark:border-slate-800 bg-slate-50/90 dark:bg-slate-950/70 shrink-0 cursor-move select-none ${
          isPip ? 'px-3 py-2' : 'flex-wrap px-3.5 py-2.5'
        }`}
      >
        <div className="flex items-center gap-2 min-w-0 flex-1">
          <span
            className={`h-2 w-2 rounded-full shrink-0 ${
              !sessionActive
                ? 'bg-slate-400'
                : takeoverActive
                ? 'bg-amber-500 animate-pulse'
                : 'bg-emerald-500 animate-pulse'
            }`}
          />
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-1.5 min-w-0 flex-wrap">
              <span className="text-xs font-semibold text-slate-900 dark:text-slate-100 truncate">
                {isPip ? (currentTitle || currentUrl || '实时浏览器') : '隔离浏览器实时桌面'}
              </span>
              {!isPip && (
                <span
                  className={`px-1.5 py-0.5 rounded text-[10px] font-medium shrink-0 ${
                    !sessionActive
                      ? 'bg-slate-200 text-slate-600 dark:bg-slate-800 dark:text-slate-400'
                      : takeoverActive
                      ? 'bg-amber-100 text-amber-800 dark:bg-amber-950/70 dark:text-amber-300'
                      : 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950/70 dark:text-emerald-300'
                  }`}
                >
                  {!sessionActive ? '会话已结束' : takeoverActive ? '人工操控中' : '只读观看'}
                </span>
              )}
              {!isPip && sessionActive && idleMinutes !== null && (
                <span
                  className="px-1.5 py-0.5 rounded text-[10px] font-mono bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-400 shrink-0"
                  title={`空闲剩余约 ${idleRemainingSeconds} 秒后自动销毁`}
                >
                  保活 {idleMinutes}m
                </span>
              )}
            </div>
            {!isPip && (currentTitle || currentUrl) && (
              <div className="text-[10px] font-mono text-slate-500 dark:text-slate-400 truncate max-w-md" title={currentUrl}>
                {currentTitle ? `${currentTitle} · ` : ''}
                {currentUrl}
              </div>
            )}
          </div>
        </div>

        {/* 右侧统一三组布局：操控组 | 窗口形态组 | 危险操作组 */}
        <div className="flex items-center gap-1 shrink-0">
          {/* 1. 操控组 */}
          <Button
            type="button"
            size="sm"
            variant={takeoverActive ? 'default' : 'outline'}
            disabled={!sessionActive || toggling}
            onClick={() => void handleToggleTakeover()}
            className={`h-7 text-[11px] cursor-pointer ${isPip ? 'px-2' : 'px-2.5'} ${
              takeoverActive
                ? 'bg-emerald-600 hover:bg-emerald-500 text-white'
                : 'border-amber-300 dark:border-amber-700 text-amber-700 dark:text-amber-300 hover:bg-amber-50 dark:hover:bg-amber-950/40'
            }`}
            title={takeoverActive ? '交还 AI 继续操控' : '接管浏览器操控'}
          >
            {toggling ? (
              <Loader2 className="h-3 w-3 mr-1 animate-spin" />
            ) : takeoverActive ? (
              <Play className="h-3 w-3 mr-1" />
            ) : (
              <Hand className="h-3 w-3 mr-1" />
            )}
            <span>{isPip ? (takeoverActive ? '交还' : '接管') : takeoverActive ? '交还 AI' : '接管操控'}</span>
          </Button>
          <button
            type="button"
            disabled={loading || toggling || !sessionActive}
            onClick={() => void handleRestartBrowser()}
            className="p-1.5 rounded-md text-slate-500 hover:text-amber-600 hover:bg-amber-50 dark:text-slate-400 dark:hover:text-amber-300 dark:hover:bg-amber-950/40 cursor-pointer disabled:opacity-40"
            title="重启浏览器窗口（保留容器与 VNC 连接）"
            aria-label="重启浏览器窗口"
          >
            <RotateCcw className={`h-3.5 w-3.5 ${toggling ? 'animate-spin' : ''}`} />
          </button>
          <button
            type="button"
            disabled={loading || !sessionActive}
            onClick={() => void loadTicket()}
            className="p-1.5 rounded-md text-slate-500 hover:text-slate-800 hover:bg-slate-200/70 dark:text-slate-400 dark:hover:text-slate-200 dark:hover:bg-slate-800 cursor-pointer disabled:opacity-40"
            title="重新连接实时桌面画面"
            aria-label="重新连接实时桌面"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          </button>

          <span className="h-4 w-px bg-slate-200 dark:bg-slate-700 mx-0.5 shrink-0" aria-hidden="true" />

          {/* 2. 窗口形态组 */}
          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-md text-slate-500 hover:text-slate-800 hover:bg-slate-200/70 dark:text-slate-400 dark:hover:text-slate-200 dark:hover:bg-slate-800 cursor-pointer"
            title="最小化到底部状态条（容器保持运行）"
            aria-label="最小化实时桌面"
          >
            <Minus className="h-3.5 w-3.5" />
          </button>
          {isPip ? (
            <button
              type="button"
              onClick={() => onModeChange?.('expanded')}
              className="p-1.5 rounded-md text-slate-500 hover:text-sky-600 hover:bg-sky-50 dark:text-slate-400 dark:hover:text-sky-300 dark:hover:bg-sky-950/50 cursor-pointer"
              title="放大为悬浮大窗"
              aria-label="放大为悬浮大窗"
            >
              <Maximize2 className="h-3.5 w-3.5" />
            </button>
          ) : (
            onModeChange && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => onModeChange('pip')}
                className="h-7 text-[11px] px-2 cursor-pointer"
                title="切回悬浮小窗"
              >
                <PictureInPicture2 className="h-3 w-3 mr-1" />
                <span>小窗</span>
              </Button>
            )
          )}

          <span className="h-4 w-px bg-slate-200 dark:bg-slate-700 mx-0.5 shrink-0" aria-hidden="true" />

          {/* 3. 危险操作组 */}
          {isPip ? (
            <button
              type="button"
              disabled={!sessionId || toggling}
              onClick={() => void handleDestroySession()}
              className="p-1.5 rounded-md text-rose-500 hover:bg-rose-50 dark:text-rose-400 dark:hover:bg-rose-950/40 cursor-pointer disabled:opacity-40"
              title="立即关闭并销毁浏览器容器"
              aria-label="销毁浏览器容器"
            >
              <Power className="h-3.5 w-3.5" />
            </button>
          ) : (
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={!sessionId || toggling}
              onClick={() => void handleDestroySession()}
              className="h-7 text-[11px] px-2 cursor-pointer border-rose-200 dark:border-rose-900/70 text-rose-600 dark:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-950/40"
              title="立即关闭并销毁浏览器容器"
            >
              <Power className="h-3 w-3 mr-1" />
              <span>销毁</span>
            </Button>
          )}
        </div>
      </div>

      {/* 接管提示横幅（仅悬浮大窗模式显示，小窗保持清爽） */}
      {!isPip && sessionActive && takeoverActive && (
        <div
          className={`px-3.5 py-1.5 border-b text-[11px] flex flex-wrap items-center justify-between gap-2 shrink-0 ${
            isGenerating
              ? 'bg-amber-100/90 dark:bg-amber-950/60 border-amber-300 dark:border-amber-700 text-amber-900 dark:text-amber-200'
              : 'bg-amber-50 dark:bg-amber-950/40 border-amber-200/80 dark:border-amber-800/70 text-amber-800 dark:text-amber-300'
          }`}
        >
          <div className="flex items-center gap-2 min-w-0">
            <ShieldAlert className={`h-3.5 w-3.5 shrink-0 ${isGenerating ? 'animate-pulse' : ''}`} />
            <span>
              {isGenerating
                ? 'AI 正在等待你交还操控 — 完成后点击「交还 AI」继续执行'
                : '当前为人工操控状态（可直接在浏览器中操作，对话区也可正常使用）；如需让 AI 接手请点击「交还 AI」'}
            </span>
          </div>
          {isGenerating && (
            <button
              type="button"
              disabled={toggling}
              onClick={() => void handleToggleTakeover()}
              className="px-2 py-0.5 rounded-md bg-emerald-600 hover:bg-emerald-500 text-white text-[10px] font-medium cursor-pointer disabled:opacity-50 shrink-0"
            >
              交还 AI
            </button>
          )}
        </div>
      )}

      {error && (
        <div className="px-3 py-1.5 bg-rose-50 dark:bg-rose-950/40 border-b border-rose-200 dark:border-rose-800 text-[11px] text-rose-700 dark:text-rose-300 shrink-0">
          {error}
        </div>
      )}

      {/* 主画面区域（小窗/悬浮大窗共享同一个 iframe，切换绝不重载断流） */}
      <div className="flex-1 min-h-0 bg-slate-950 flex items-center justify-center relative">
        {!sessionActive ? (
          <div className="text-center space-y-1.5 p-4">
            <Monitor className="h-7 w-7 text-slate-600 mx-auto" />
            <p className="text-xs font-medium text-slate-300">浏览器会话已结束并销毁</p>
            {!isPip && (
              <p className="text-[11px] text-slate-500">如需回顾页面可查看对话中的静态截图。</p>
            )}
          </div>
        ) : loading && !viewerUrl ? (
          <div className="flex items-center gap-2 text-xs text-slate-300">
            <Loader2 className="h-4 w-4 animate-spin text-sky-400" />
            <span>正在连接实时桌面…</span>
          </div>
        ) : viewerUrl && isSafeLiveViewerUrl(viewerUrl) ? (
          <iframe
            key={`${sessionId}-${iframeKey}`}
            src={viewerUrl}
            sandbox="allow-scripts"
            title="隔离浏览器实时桌面"
            className={`w-full h-full border-0 bg-slate-950 ${isInteracting ? 'pointer-events-none' : ''}`}
          />
        ) : null}

        {!isPip && (
          <div
            onMouseDown={handleResizeMouseDown}
            title="拖拽调整悬浮大窗尺寸"
            aria-label="调整浏览器窗口尺寸"
            className="absolute bottom-0 right-0 w-4 h-4 cursor-nwse-resize z-20 flex items-end justify-end p-0.5 select-none"
          >
            <span className="w-2.5 h-2.5 border-r-2 border-b-2 border-slate-400/70 rounded-br-xs" />
          </div>
        )}
      </div>
    </aside>
  )
}
