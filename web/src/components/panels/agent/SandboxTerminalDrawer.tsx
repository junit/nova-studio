import React, { useCallback, useEffect, useRef, useState } from 'react'
import { Terminal } from '@xterm/xterm'
import { FitAddon } from '@xterm/addon-fit'
import '@xterm/xterm/css/xterm.css'
import {
  Download,
  Eraser,
  Maximize2,
  Minimize2,
  RefreshCw,
  RotateCcw,
  Terminal as TerminalIcon,
  Upload,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { getAccessToken } from '@/lib/auth'
import { extractApiError } from '@/lib/http'
import {
  buildTerminalWsUrl,
  formatTerminalResizeFrame,
  getTerminalTheme,
  parseTerminalControlFrame,
} from '@/lib/sandbox-terminal'

export interface SandboxTerminalDrawerProps {
  open: boolean
  expanded?: boolean
  onExpandedChange?: (expanded: boolean) => void
  onClose: () => void
  botId: string
  readOnly?: boolean
  onConnectionChange?: (connected: boolean) => void
  onWorkspaceSynced?: (result: { syncedFiles: string[]; snapshotId: string | null }) => void
  showToast?: (toast: { type: 'success' | 'error' | 'info'; message: string }, duration?: number) => void
}

type ConnStatus = 'idle' | 'connecting' | 'connected' | 'disconnected' | 'error'

function isDocumentDark(): boolean {
  if (typeof document === 'undefined') return false
  return document.documentElement.classList.contains('dark')
}

export const SandboxTerminalDrawer: React.FC<SandboxTerminalDrawerProps> = ({
  open,
  expanded = false,
  onExpandedChange,
  onClose,
  botId,
  readOnly = false,
  onConnectionChange,
  onWorkspaceSynced,
  showToast,
}) => {
  const [status, setStatus] = useState<ConnStatus>('idle')
  const [backendLabel, setBackendLabel] = useState<string>('')
  const [errorMsg, setErrorMsg] = useState<string>('')
  const [syncingPull, setSyncingPull] = useState(false)
  const [syncingPush, setSyncingPush] = useState(false)
  const [resetting, setResetting] = useState(false)
  const [confirmReset, setConfirmReset] = useState(false)
  const [unsyncedFiles, setUnsyncedFiles] = useState<string[]>([])
  const [autoSyncFiles, setAutoSyncFiles] = useState<string[]>([])
  const [manualOnlyFiles, setManualOnlyFiles] = useState<string[]>([])
  const [hostOnlyFiles, setHostOnlyFiles] = useState<string[]>([])
  const [serverReadOnly, setServerReadOnly] = useState(false)
  const effectiveReadOnly = readOnly || serverReadOnly

  const mountRef = useRef<HTMLDivElement | null>(null)
  const termRef = useRef<Terminal | null>(null)
  const fitRef = useRef<FitAddon | null>(null)
  const wsRef = useRef<WebSocket | null>(null)
  const connectSeqRef = useRef(0)
  const statusCheckTimerRef = useRef<number | null>(null)
  const onConnectionChangeRef = useRef(onConnectionChange)
  onConnectionChangeRef.current = onConnectionChange
  const effectiveReadOnlyRef = useRef(effectiveReadOnly)
  effectiveReadOnlyRef.current = effectiveReadOnly

  const authHeaders = useCallback((jsonBody = false): Record<string, string> => {
    const token = getAccessToken()
    const headers: Record<string, string> = {}
    if (token) headers.Authorization = `Bearer ${token}`
    if (jsonBody) headers['Content-Type'] = 'application/json'
    return headers
  }, [])

  const refreshWorkspaceStatus = useCallback(async () => {
    if (!botId) return
    try {
      const res = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/sandbox/workspace/status`, {
        headers: authHeaders(),
        cache: 'no-store',
      })
      if (!res.ok) return
      const data = await res.json()
      const toStrList = (val: unknown): string[] =>
        Array.isArray(val) ? val.map((v: unknown) => String(v)) : []
      setUnsyncedFiles(toStrList(data?.unsynced_files))
      setAutoSyncFiles(toStrList(data?.auto_sync_files))
      setManualOnlyFiles(toStrList(data?.manual_only_files))
      setHostOnlyFiles(toStrList(data?.host_only_files))
    } catch {
      // Best-effort status check; ignore transient errors.
    }
  }, [authHeaders, botId])

  const scheduleWorkspaceStatusCheck = useCallback((delayMs = 1200) => {
    if (statusCheckTimerRef.current !== null) {
      window.clearTimeout(statusCheckTimerRef.current)
    }
    statusCheckTimerRef.current = window.setTimeout(() => {
      statusCheckTimerRef.current = null
      void refreshWorkspaceStatus()
    }, delayMs)
  }, [refreshWorkspaceStatus])

  const closeActiveSocket = useCallback(() => {
    const ws = wsRef.current
    wsRef.current = null
    if (ws) {
      try {
        ws.onopen = null
        ws.onmessage = null
        ws.onerror = null
        ws.onclose = null
        if (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING) {
          ws.close()
        }
      } catch {
        // Ignore teardown close errors.
      }
    }
    onConnectionChangeRef.current?.(false)
  }, [])

  const sendResize = useCallback(() => {
    const fit = fitRef.current
    const term = termRef.current
    const ws = wsRef.current
    if (!fit || !term) return
    try {
      fit.fit()
    } catch {
      return
    }
    if (ws && ws.readyState === WebSocket.OPEN) {
      try {
        ws.send(formatTerminalResizeFrame(term.rows, term.cols))
      } catch {
        // Ignore transient send errors.
      }
    }
  }, [])

  const connect = useCallback(async () => {
    if (!open || !botId) return
    const seq = ++connectSeqRef.current
    closeActiveSocket()
    setStatus('connecting')
    setErrorMsg('')
    try {
      const ticketRes = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/sandbox/terminal/ticket`,
        {
          method: 'POST',
          headers: authHeaders(true),
          body: JSON.stringify({ sync_workspace: true, read_only: readOnly }),
        },
      )
      if (!ticketRes.ok) {
        throw new Error(await extractApiError(ticketRes, '获取沙箱终端连接票据失败'))
      }
      const ticketData = await ticketRes.json()
      if (seq !== connectSeqRef.current) return

      const backend = String(ticketData.backend || '').trim().toLowerCase()
      setBackendLabel(backend === 'remote' ? 'Remote' : backend === 'docker' ? 'Docker' : '')
      setServerReadOnly(Boolean(ticketData.read_only || ticketData.forced_read_only))
      if (ticketData.workspace_synced_count > 0 && showToast) {
        showToast({
          type: 'info',
          message: `已自动同步 ${ticketData.workspace_synced_count} 个工作区文件到容器 /work`,
        })
      }

      const fit = fitRef.current
      const term = termRef.current
      if (fit && term) {
        try {
          fit.fit()
        } catch {
          // Layout may still be settling.
        }
      }
      const wsUrl = buildTerminalWsUrl(
        String(ticketData.ws_url || `/api/agent/bots/${encodeURIComponent(botId)}/sandbox/terminal/ws`),
        String(ticketData.ticket || ''),
        { rows: term?.rows || 24, cols: term?.cols || 80 },
      )
      const ws = new WebSocket(wsUrl)
      ws.binaryType = 'arraybuffer'
      wsRef.current = ws

      ws.onopen = () => {
        if (seq !== connectSeqRef.current) {
          ws.close()
          return
        }
        setStatus('connected')
        setErrorMsg('')
        onConnectionChangeRef.current?.(true)
        sendResize()
        scheduleWorkspaceStatusCheck(1200)
        termRef.current?.focus()
      }

      ws.onmessage = (event) => {
        if (seq !== connectSeqRef.current) return
        const currentTerm = termRef.current
        if (!currentTerm) return
        if (event.data instanceof ArrayBuffer) {
          currentTerm.write(new Uint8Array(event.data))
          return
        }
        if (typeof event.data === 'string') {
          const ctrl = parseTerminalControlFrame(event.data)
          if (!ctrl) {
            currentTerm.write(event.data)
            return
          }
          if (ctrl.type === 'ready') {
            if (ctrl.backend) {
              setBackendLabel(ctrl.backend === 'remote' ? 'Remote' : 'Docker')
            }
            if (ctrl.read_only === true) {
              setServerReadOnly(true)
            }
            if (ctrl.reattached) {
              currentTerm.writeln('\r\n\x1b[90m[已重连到现有沙箱终端会话]\x1b[0m')
            }
            sendResize()
          } else if (ctrl.type === 'exit') {
            currentTerm.writeln(`\r\n\x1b[33m[沙箱 Shell 已退出，code=${ctrl.code ?? '?'}]\x1b[0m`)
            setStatus('disconnected')
            onConnectionChangeRef.current?.(false)
          } else if (ctrl.type === 'error') {
            const msg = ctrl.error || '终端连接异常'
            if (ctrl.code === 'read_only') {
              showToast?.({ type: 'info', message: msg })
              return
            }
            setErrorMsg(msg)
            setStatus('error')
            onConnectionChangeRef.current?.(false)
          }
        }
      }

      ws.onerror = () => {
        if (seq !== connectSeqRef.current) return
        setErrorMsg('终端 WebSocket 连接异常')
        setStatus('error')
        onConnectionChangeRef.current?.(false)
      }

      ws.onclose = (event) => {
        if (seq !== connectSeqRef.current) return
        wsRef.current = null
        onConnectionChangeRef.current?.(false)
        setStatus((prev) => (prev === 'error' ? prev : 'disconnected'))
        if (event.code === 1008 && event.reason) {
          setErrorMsg(`连接被拒绝：${event.reason}`)
          setStatus('error')
        }
      }
    } catch (err: any) {
      if (seq !== connectSeqRef.current) return
      const msg = String(err?.message || err || '连接失败')
      setErrorMsg(msg)
      setStatus('error')
      onConnectionChangeRef.current?.(false)
    }
  }, [authHeaders, botId, closeActiveSocket, open, readOnly, sendResize, showToast])

  // Reset server-imposed read-only latch when drawer closes or switches bot
  useEffect(() => {
    if (!open) {
      setServerReadOnly(false)
    }
  }, [open, botId])

  // Initialize xterm instance whenever drawer opens
  useEffect(() => {
    if (!open || !mountRef.current) {
      closeActiveSocket()
      return
    }
    const term = new Terminal({
      cursorBlink: !effectiveReadOnlyRef.current,
      disableStdin: effectiveReadOnlyRef.current,
      fontSize: 13,
      lineHeight: 1.35,
      fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace',
      theme: getTerminalTheme(isDocumentDark()),
      scrollback: 5000,
    })
    const fit = new FitAddon()
    term.loadAddon(fit)
    term.open(mountRef.current)
    termRef.current = term
    fitRef.current = fit

    const encoder = new TextEncoder()
    const dataDisposable = term.onData((data) => {
      if (effectiveReadOnlyRef.current) return
      const ws = wsRef.current
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(encoder.encode(data))
        if (data.includes('\r') || data.includes('\n')) {
          scheduleWorkspaceStatusCheck(1200)
        }
      }
    })

    let resizeTimer: number | null = null
    const resizeObserver = new ResizeObserver(() => {
      if (resizeTimer !== null) window.clearTimeout(resizeTimer)
      resizeTimer = window.setTimeout(() => {
        sendResize()
      }, 80)
    })
    resizeObserver.observe(mountRef.current)

    const themeObserver = new MutationObserver(() => {
      term.options.theme = getTerminalTheme(isDocumentDark())
    })
    themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['class'] })

    void connect()

    return () => {
      connectSeqRef.current += 1
      if (resizeTimer !== null) window.clearTimeout(resizeTimer)
      if (statusCheckTimerRef.current !== null) {
        window.clearTimeout(statusCheckTimerRef.current)
        statusCheckTimerRef.current = null
      }
      resizeObserver.disconnect()
      themeObserver.disconnect()
      dataDisposable.dispose()
      closeActiveSocket()
      term.dispose()
      termRef.current = null
      fitRef.current = null
    }
  }, [open, botId, readOnly, closeActiveSocket, connect, scheduleWorkspaceStatusCheck, sendResize])

  useEffect(() => {
    const term = termRef.current
    if (!term) return
    term.options.disableStdin = effectiveReadOnly
    term.options.cursorBlink = !effectiveReadOnly
  }, [effectiveReadOnly])

  useEffect(() => {
    if (!open || status !== 'connected') return
    const interval = window.setInterval(() => {
      void refreshWorkspaceStatus()
    }, 8000)
    return () => window.clearInterval(interval)
  }, [open, status, refreshWorkspaceStatus])

  useEffect(() => {
    if (!open) return
    const timer = window.setTimeout(() => sendResize(), 90)
    return () => window.clearTimeout(timer)
  }, [expanded, open, sendResize])

  const handlePullWorkspace = async () => {
    if (!botId || syncingPull) return
    setSyncingPull(true)
    try {
      const res = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/sandbox/workspace/pull`, {
        method: 'POST',
        headers: authHeaders(true),
        body: JSON.stringify({ read_only: effectiveReadOnly }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '同步 /work 到工作区失败'))
      }
      const data = await res.json()
      const syncedFiles: string[] = Array.isArray(data?.synced_files) ? data.synced_files : []
      const snapshotId: string | null = data?.snapshot_id ? String(data.snapshot_id) : null
      onWorkspaceSynced?.({ syncedFiles, snapshotId })
      const msg =
        syncedFiles.length > 0
          ? `已同步 ${syncedFiles.length} 个文件到工作区${snapshotId ? `（快照 ${snapshotId.slice(0, 8)}）` : ''}`
          : `容器 /work 无新增变更（${Number(data?.unchanged_count || 0)} 个文件一致）`
      showToast?.({ type: 'success', message: msg })
      void refreshWorkspaceStatus()
    } catch (err: any) {
      showToast?.({ type: 'error', message: String(err?.message || err) })
    } finally {
      setSyncingPull(false)
    }
  }

  const handlePushWorkspace = async () => {
    if (!botId || syncingPush) return
    setSyncingPush(true)
    try {
      const res = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/sandbox/workspace/push`, {
        method: 'POST',
        headers: authHeaders(true),
        body: JSON.stringify({ prune_writable_areas: false, ensure: true }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '拉入工作区文件到沙箱失败'))
      }
      const data = await res.json()
      showToast?.({
        type: 'success',
        message: `已推入 ${Number(data?.pushed_count || 0)} 个工作区文件到容器 /work`,
      })
      void refreshWorkspaceStatus()
    } catch (err: any) {
      showToast?.({ type: 'error', message: String(err?.message || err) })
    } finally {
      setSyncingPush(false)
    }
  }

  const handleResetContainer = async () => {
    if (!botId || resetting) return
    if (!confirmReset) {
      setConfirmReset(true)
      return
    }
    setConfirmReset(false)
    setResetting(true)
    try {
      closeActiveSocket()
      const res = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/sandbox/terminal/reset`, {
        method: 'POST',
        headers: authHeaders(),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '重置沙箱容器失败'))
      }
      termRef.current?.clear()
      setUnsyncedFiles([])
      setAutoSyncFiles([])
      setManualOnlyFiles([])
      setHostOnlyFiles([])
      showToast?.({ type: 'info', message: '沙箱容器已重置，正在重新连接…' })
      await connect()
    } catch (err: any) {
      showToast?.({ type: 'error', message: String(err?.message || err) })
    } finally {
      setResetting(false)
    }
  }

  const handleClose = () => {
    if (effectiveReadOnly) {
      if (unsyncedFiles.length > 0) {
        showToast?.({
          type: 'info',
          message: `只读模式下不会写回容器 /work 的 ${unsyncedFiles.length} 个变更`,
        })
      }
    } else if (manualOnlyFiles.length > 0) {
      const autoHint = autoSyncFiles.length > 0
        ? `；标准目录 ${autoSyncFiles.length} 个变更已触发自动同步`
        : ''
      showToast?.({
        type: 'info',
        message: `/work 根目录有 ${manualOnlyFiles.length} 个文件不会自动同步，如需保留请下次打开点「同步到工作区」${autoHint}`,
      })
    } else if (autoSyncFiles.length > 0) {
      showToast?.({
        type: 'info',
        message: `已触发 ${autoSyncFiles.length} 个标准目录文件自动同步到工作区`,
      })
    }
    onClose()
  }

  const pullButtonTitle = (() => {
    if (effectiveReadOnly) return '只读安全模式下不可写回工作区'
    if (unsyncedFiles.length === 0) return '将容器 /work 变更同步回宿主工作区并生成快照'
    const parts: string[] = []
    if (autoSyncFiles.length > 0) {
      parts.push(`标准目录（断开自动同步）：${autoSyncFiles.slice(0, 4).join(', ')}${autoSyncFiles.length > 4 ? ' 等' : ''}`)
    }
    if (manualOnlyFiles.length > 0) {
      parts.push(`根目录/非标准路径（需手动拉取）：${manualOnlyFiles.slice(0, 4).join(', ')}${manualOnlyFiles.length > 4 ? ' 等' : ''}`)
    }
    if (parts.length === 0) {
      parts.push(`未同步变更：${unsyncedFiles.slice(0, 5).join(', ')}${unsyncedFiles.length > 5 ? ' 等' : ''}`)
    }
    return parts.join('；')
  })()

  const pushButtonTitle = (() => {
    if (effectiveReadOnly) return '只读安全模式下禁止向沙箱推送工作区'
    if (hostOnlyFiles.length === 0) return '将宿主工作区文件推入容器 /work'
    const preview = `${hostOnlyFiles.slice(0, 5).join(', ')}${hostOnlyFiles.length > 5 ? ' 等' : ''}`
    return `宿主工作区有 ${hostOnlyFiles.length} 个文件不在容器 /work 中（容器删除不会自动删宿主文件）：${preview}。点击可重新拉入容器，或在工作区面板手动删除`
  })()

  if (!open) return null

  const statusMeta =
    status === 'connected'
      ? { label: '已连接', dot: 'bg-emerald-500', text: 'text-emerald-700 dark:text-emerald-300' }
      : status === 'connecting'
      ? { label: '连接中', dot: 'bg-amber-500 animate-pulse', text: 'text-amber-700 dark:text-amber-300' }
      : status === 'error'
      ? { label: '异常', dot: 'bg-rose-500', text: 'text-rose-700 dark:text-rose-300' }
      : { label: '已断开', dot: 'bg-slate-400', text: 'text-slate-600 dark:text-slate-400' }

  return (
    <aside
      data-testid="sandbox-terminal-drawer"
      className={`fixed z-50 flex flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xl dark:border-slate-700 dark:bg-slate-950 ${
        expanded
          ? 'inset-3 sm:inset-6'
          : 'inset-x-2 bottom-2 h-[52vh] min-h-[300px] sm:inset-x-auto sm:right-4 sm:bottom-4 sm:w-[min(860px,calc(100vw-2rem))] sm:h-[420px]'
      }`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 bg-slate-50 px-3 py-2 dark:border-slate-800 dark:bg-slate-900">
        <div className="flex min-w-0 items-center gap-2">
          <TerminalIcon className="h-4 w-4 shrink-0 text-emerald-600 dark:text-emerald-400" />
          <span className="truncate text-xs font-semibold text-slate-800 dark:text-slate-100">
            沙箱终端
          </span>
          <span className={`inline-flex items-center gap-1 rounded-full border border-slate-200 bg-white px-2 py-0.5 text-[10px] font-medium dark:border-slate-700 dark:bg-slate-800 ${statusMeta.text}`}>
            <span className={`h-1.5 w-1.5 rounded-full ${statusMeta.dot}`} />
            {statusMeta.label}
          </span>
          {backendLabel && (
            <span className="hidden rounded bg-slate-200/80 px-1.5 py-0.5 font-mono text-[10px] text-slate-600 sm:inline dark:bg-slate-800 dark:text-slate-300">
              {backendLabel}
            </span>
          )}
          {effectiveReadOnly && (
            <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 dark:bg-amber-950/60 dark:text-amber-300">
              只读
            </span>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-1">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={syncingPull || effectiveReadOnly}
            onClick={() => void handlePullWorkspace()}
            className={`h-7 px-2 text-[11px] cursor-pointer ${
              unsyncedFiles.length > 0 && !effectiveReadOnly
                ? 'border-amber-400 bg-amber-50 text-amber-800 hover:bg-amber-100 dark:border-amber-600 dark:bg-amber-950/60 dark:text-amber-200 dark:hover:bg-amber-900/60'
                : ''
            }`}
            title={pullButtonTitle}
          >
            <Upload className="mr-1 h-3 w-3" />
            <span>
              {syncingPull
                ? '同步中'
                : unsyncedFiles.length > 0
                ? `同步到工作区 (${unsyncedFiles.length})`
                : '同步到工作区'}
            </span>
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={syncingPush || effectiveReadOnly}
            onClick={() => void handlePushWorkspace()}
            className="h-7 px-2 text-[11px] cursor-pointer"
            title={pushButtonTitle}
          >
            <Download className="mr-1 h-3 w-3" />
            <span>
              {syncingPush
                ? '拉入中'
                : hostOnlyFiles.length > 0 && !effectiveReadOnly
                ? `从工作区拉入 (${hostOnlyFiles.length})`
                : '从工作区拉入'}
            </span>
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => termRef.current?.clear()}
            className="h-7 px-1.5 text-slate-600 dark:text-slate-300 cursor-pointer"
            title="清屏"
            aria-label="清屏"
          >
            <Eraser className="h-3.5 w-3.5" />
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={status === 'connecting'}
            onClick={() => void connect()}
            className="h-7 px-1.5 text-slate-600 dark:text-slate-300 cursor-pointer"
            title="重新连接（回放历史缓冲）"
            aria-label="重新连接"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${status === 'connecting' ? 'animate-spin' : ''}`} />
          </Button>
          {confirmReset ? (
            <div className="inline-flex items-center gap-1 rounded-md border border-rose-300 bg-rose-50 px-1.5 py-0.5 dark:border-rose-800 dark:bg-rose-950/60">
              <span className="text-[10px] text-rose-700 dark:text-rose-300">
                {unsyncedFiles.length > 0
                  ? `有 ${unsyncedFiles.length} 个未同步文件，确认重置？`
                  : '确认重置？'}
              </span>
              <button
                type="button"
                disabled={resetting}
                onClick={() => void handleResetContainer()}
                className="rounded bg-rose-600 px-1.5 py-0.5 text-[10px] font-medium text-white hover:bg-rose-700 cursor-pointer"
              >
                重置
              </button>
              <button
                type="button"
                onClick={() => setConfirmReset(false)}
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
              disabled={resetting || effectiveReadOnly}
              onClick={() => void handleResetContainer()}
              className="h-7 px-1.5 text-rose-600 hover:text-rose-700 dark:text-rose-400 cursor-pointer"
              title={effectiveReadOnly ? '只读安全模式下禁止重置容器' : '重置容器'}
              aria-label="重置容器"
            >
              <RotateCcw className="h-3.5 w-3.5" />
            </Button>
          )}
          {onExpandedChange && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => onExpandedChange(!expanded)}
              className="h-7 px-1.5 text-slate-600 dark:text-slate-300 cursor-pointer"
              title={expanded ? '还原尺寸' : '放大终端'}
              aria-label={expanded ? '还原尺寸' : '放大终端'}
            >
              {expanded ? <Minimize2 className="h-3.5 w-3.5" /> : <Maximize2 className="h-3.5 w-3.5" />}
            </Button>
          )}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={handleClose}
            className="h-7 px-1.5 text-slate-600 dark:text-slate-300 cursor-pointer"
            title="关闭面板（保留容器与会话缓冲）"
            aria-label="关闭终端面板"
          >
            <X className="h-3.5 w-3.5" />
          </Button>
        </div>
      </div>

      {errorMsg && (
        <div className="border-b border-rose-200 bg-rose-50 px-3 py-1.5 text-[11px] text-rose-700 dark:border-rose-900/60 dark:bg-rose-950/50 dark:text-rose-300">
          {errorMsg}
        </div>
      )}

      <div
        ref={mountRef}
        className="min-h-0 flex-1 overflow-hidden bg-slate-50 p-1.5 dark:bg-[#090d16]"
      />
    </aside>
  )
}
