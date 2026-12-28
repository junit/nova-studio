import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  Camera,
  GitBranch,
  History,
  Loader2,
  Paperclip,
  RotateCcw,
  Undo2,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  buildRewindTimeline,
  findMatchingSnapshotForTurn,
  resolveInitialRewindSelection,
} from '@/lib/rewind-timeline'
import type { WorkspaceSnapshotItem } from './AgentBranchSnapshotDialog'
import type { AttachmentData, ChatMessage } from './types'

export interface RewindDialogInitialSelection {
  messageId?: string
  turnsBack?: number
  restoreWorkspace?: boolean
}

type RewindMode = 'rewind_chat' | 'rewind_with_workspace' | 'safe_fork'

interface AgentRewindDialogProps {
  isOpen: boolean
  activeBotId: string
  activeBotName: string
  messages: ChatMessage[]
  hasMoreHistory?: boolean
  initialSelection?: RewindDialogInitialSelection | null
  isBusy?: boolean
  onClose: () => void
  onConfirmRewind: (opts: {
    messageId: string
    uiMessageId: string
    restoreWorkspace: boolean
    fallbackPrompt: string
  }) => Promise<boolean>
  onConfirmSafeFork: (opts: {
    messageId: string
    uiMessageId: string
    fallbackPrompt: string
    fallbackAttachments?: AttachmentData[]
    fallbackCommand?: NonNullable<ChatMessage['metadata']>['command']
  }) => Promise<boolean>
}

function formatClock(ts?: string): string {
  if (!ts) return ''
  try {
    const d = new Date(ts)
    if (Number.isNaN(d.getTime())) return ''
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  } catch {
    return ''
  }
}

function formatSnapshotTime(ts: number): string {
  if (!ts) return '-'
  try {
    return new Date(ts * 1000).toLocaleString()
  } catch {
    return '-'
  }
}

export function AgentRewindDialog({
  isOpen,
  activeBotId,
  activeBotName,
  messages,
  hasMoreHistory = false,
  initialSelection = null,
  isBusy = false,
  onClose,
  onConfirmRewind,
  onConfirmSafeFork,
}: AgentRewindDialogProps) {
  const entries = useMemo(() => buildRewindTimeline(messages), [messages])
  const messagesById = useMemo(() => {
    const map = new Map<string, ChatMessage>()
    for (const msg of messages) {
      map.set(msg.id, msg)
    }
    return map
  }, [messages])

  const [snapshots, setSnapshots] = useState<WorkspaceSnapshotItem[]>([])
  const [loadingSnapshots, setLoadingSnapshots] = useState(false)
  const [snapshotNotice, setSnapshotNotice] = useState('')
  const [selectedId, setSelectedId] = useState<string>('')
  const [mode, setMode] = useState<RewindMode>('rewind_chat')
  const [submitting, setSubmitting] = useState(false)
  const modeTouchedRef = useRef(false)
  const selectedRowRef = useRef<HTMLButtonElement | null>(null)
  const fetchEpochRef = useRef(0)

  const selectedEntry = useMemo(
    () => entries.find((entry) => entry.messageId === selectedId) || entries[0] || null,
    [entries, selectedId],
  )

  const matchedSnapshot = useMemo(
    () => (selectedEntry ? findMatchingSnapshotForTurn(selectedEntry.timestamp, snapshots) : null),
    [selectedEntry, snapshots],
  )

  useEffect(() => {
    if (!isOpen) return
    modeTouchedRef.current = false
    const picked = resolveInitialRewindSelection(entries, {
      messageId: initialSelection?.messageId,
      turnsBack: initialSelection?.turnsBack,
    })
    setSelectedId(picked?.messageId || '')
    setMode('rewind_chat')
    setSnapshotNotice('')
    setSnapshots([])
  }, [isOpen, activeBotId, initialSelection?.messageId, initialSelection?.turnsBack])

  useEffect(() => {
    if (!isOpen || !activeBotId) return
    const epoch = ++fetchEpochRef.current
    const controller = new AbortController()
    setLoadingSnapshots(true)
    setSnapshotNotice('')
    void (async () => {
      try {
        const resp = await fetch(
          `/api/agent/bots/${encodeURIComponent(activeBotId)}/snapshots?limit=50`,
          { credentials: 'same-origin', signal: controller.signal },
        )
        const data = await resp.json().catch(() => ({}))
        if (epoch !== fetchEpochRef.current) return
        if (!resp.ok) {
          setSnapshotNotice('未能加载工作区快照列表，仍可正常回退对话或安全分叉')
          return
        }
        const list = Array.isArray(data.snapshots) ? (data.snapshots as WorkspaceSnapshotItem[]) : []
        setSnapshots(list)
      } catch (err) {
        if ((err as { name?: string })?.name === 'AbortError' || epoch !== fetchEpochRef.current) {
          return
        }
        setSnapshotNotice('未能加载工作区快照列表，仍可正常回退对话或安全分叉')
      } finally {
        if (epoch === fetchEpochRef.current) {
          setLoadingSnapshots(false)
        }
      }
    })()
    return () => {
      controller.abort()
    }
  }, [isOpen, activeBotId])

  useEffect(() => {
    if (!isOpen || loadingSnapshots) return
    if (initialSelection?.restoreWorkspace && !modeTouchedRef.current && matchedSnapshot) {
      setMode('rewind_with_workspace')
      return
    }
    if (mode === 'rewind_with_workspace' && !matchedSnapshot) {
      setMode('rewind_chat')
    }
  }, [isOpen, loadingSnapshots, initialSelection?.restoreWorkspace, matchedSnapshot, mode])

  useEffect(() => {
    if (!isOpen) return
    selectedRowRef.current?.scrollIntoView({ block: 'nearest' })
  }, [isOpen, selectedId])

  const busy = isBusy || submitting

  const handleConfirm = async () => {
    if (!selectedEntry || busy) return
    setSubmitting(true)
    try {
      let ok = false
      if (mode === 'safe_fork') {
        const originMsg = messagesById.get(selectedEntry.messageId)
        ok = await onConfirmSafeFork({
          messageId: selectedEntry.persistedMessageId,
          uiMessageId: selectedEntry.messageId,
          fallbackPrompt: selectedEntry.content,
          fallbackAttachments: originMsg?.attachments,
          fallbackCommand: originMsg?.metadata?.command,
        })
      } else {
        ok = await onConfirmRewind({
          messageId: selectedEntry.persistedMessageId,
          uiMessageId: selectedEntry.messageId,
          restoreWorkspace: mode === 'rewind_with_workspace' && Boolean(matchedSnapshot),
          fallbackPrompt: selectedEntry.content,
        })
      }
      if (ok) {
        onClose()
      }
    } finally {
      setSubmitting(false)
    }
  }

  useEffect(() => {
    if (!isOpen) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        e.stopPropagation()
        if (!busy) onClose()
        return
      }
      if (entries.length === 0 || busy) return
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault()
        e.stopPropagation()
        const idx = entries.findIndex((entry) => entry.messageId === selectedEntry?.messageId)
        const baseIdx = idx >= 0 ? idx : 0
        const delta = e.key === 'ArrowDown' ? 1 : -1
        const nextIdx = (baseIdx + delta + entries.length) % entries.length
        setSelectedId(entries[nextIdx].messageId)
        return
      }
      if (e.key === 'Enter' && !e.shiftKey && !e.metaKey && !e.ctrlKey && !e.altKey) {
        const activeTag = document.activeElement?.tagName?.toLowerCase()
        if (activeTag === 'button' || activeTag === 'a') return
        e.preventDefault()
        e.stopPropagation()
        void handleConfirm()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  if (!isOpen) return null

  const confirmLabel =
    mode === 'safe_fork'
      ? '安全分叉并填回原提问'
      : mode === 'rewind_with_workspace'
        ? '回退对话并恢复文件快照'
        : '回退对话并填回原提问'

  return createPortal(
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/60 backdrop-blur-xs p-3 sm:p-5"
      onClick={() => {
        if (!busy) onClose()
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="回退时间线"
        className="w-full max-w-2xl max-h-[85vh] flex flex-col rounded-2xl bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 shadow-2xl overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-start justify-between gap-3 px-5 py-4 border-b border-slate-200 dark:border-slate-800">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <History className="h-4 w-4 text-amber-500 shrink-0" />
              <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100 truncate">
                回退时间线 · {activeBotName || '当前智能体'}
              </h2>
            </div>
            <p className="mt-1 text-[11px] text-slate-500 dark:text-slate-400">
              选择要回退到的那一轮提问（使用 ↑↓ 切换，Esc 关闭）。操作前会明确展示受影响范围与可用快照。
            </p>
          </div>
          <button
            type="button"
            disabled={busy}
            onClick={onClose}
            className="p-1.5 rounded-lg text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors cursor-pointer disabled:opacity-50"
            title="关闭"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex-1 min-h-0 overflow-y-auto px-4 py-3 space-y-2">
          {snapshotNotice && (
            <div className="rounded-lg border border-amber-200/80 dark:border-amber-800/70 bg-amber-50/70 dark:bg-amber-950/30 px-3 py-2 text-[11px] text-amber-700 dark:text-amber-300">
              {snapshotNotice}
            </div>
          )}

          {entries.length === 0 ? (
            <div className="py-12 text-center text-xs text-slate-500 dark:text-slate-400">
              当前没有可回退的提问记录。
            </div>
          ) : (
            entries.map((entry) => {
              const isSelected = selectedEntry?.messageId === entry.messageId
              const snap = findMatchingSnapshotForTurn(entry.timestamp, snapshots)
              const clock = formatClock(entry.timestamp)
              return (
                <button
                  key={entry.messageId}
                  ref={isSelected ? selectedRowRef : null}
                  type="button"
                  onClick={() => setSelectedId(entry.messageId)}
                  className={`w-full text-left rounded-xl border p-3 transition-all cursor-pointer ${
                    isSelected
                      ? 'border-amber-400 dark:border-amber-500 bg-amber-50/70 dark:bg-amber-950/25 shadow-xs'
                      : 'border-slate-200 dark:border-slate-800 hover:border-slate-300 dark:hover:border-slate-700 hover:bg-slate-50 dark:hover:bg-slate-800/50'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2 mb-1">
                    <div className="flex items-center gap-1.5 min-w-0">
                      <span className="inline-flex items-center px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-800 text-[10px] font-mono font-semibold text-slate-600 dark:text-slate-300">
                        #{entry.turnIndex}
                      </span>
                      {entry.turnsFromEnd === 1 && (
                        <span className="inline-flex items-center px-1.5 py-0.5 rounded bg-blue-100/80 dark:bg-blue-900/40 text-[10px] font-medium text-blue-700 dark:text-blue-300">
                          最新一轮
                        </span>
                      )}
                      {clock && (
                        <span className="text-[10px] font-mono text-slate-400">{clock}</span>
                      )}
                      {entry.attachmentCount > 0 && (
                        <span className="inline-flex items-center gap-0.5 text-[10px] text-slate-500 dark:text-slate-400">
                          <Paperclip className="h-2.5 w-2.5" />
                          {entry.attachmentCount}
                        </span>
                      )}
                      {snap && (
                        <span className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-emerald-100/80 dark:bg-emerald-900/40 text-[10px] font-medium text-emerald-700 dark:text-emerald-300">
                          <Camera className="h-2.5 w-2.5" />
                          含文件快照
                        </span>
                      )}
                    </div>
                    <span className="text-[10px] text-amber-700 dark:text-amber-300 font-medium shrink-0">
                      将移除 {entry.removedCount} 条消息
                    </span>
                  </div>
                  <div className="text-xs font-medium text-slate-900 dark:text-slate-100 line-clamp-2 whitespace-pre-wrap break-words">
                    {entry.content || '（空消息 / 仅附件）'}
                  </div>
                  {entry.replyPreview && (
                    <div className="mt-1 text-[11px] text-slate-500 dark:text-slate-400 truncate">
                      回复：{entry.replyPreview}
                    </div>
                  )}
                </button>
              )
            })
          )}

          {hasMoreHistory && entries.length > 0 && (
            <p className="pt-1 text-center text-[11px] text-slate-400 dark:text-slate-500">
              当前展示已加载的 {entries.length} 轮，滚动到对话顶部加载更早历史可查看全部。
            </p>
          )}
        </div>

        {selectedEntry && (
          <div className="border-t border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/40 px-5 py-3.5 space-y-3">
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
              <button
                type="button"
                disabled={busy}
                onClick={() => {
                  modeTouchedRef.current = true
                  setMode('rewind_chat')
                }}
                className={`text-left rounded-xl border p-2.5 transition-all cursor-pointer disabled:opacity-50 ${
                  mode === 'rewind_chat'
                    ? 'border-amber-400 dark:border-amber-500 bg-white dark:bg-slate-900 ring-1 ring-amber-400/50'
                    : 'border-slate-200 dark:border-slate-800 bg-white/60 dark:bg-slate-900/60 hover:border-slate-300 dark:hover:border-slate-700'
                }`}
              >
                <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-800 dark:text-slate-100">
                  <Undo2 className="h-3.5 w-3.5 text-amber-500 shrink-0" />
                  仅回退对话
                </div>
                <p className="mt-1 text-[10px] leading-snug text-slate-500 dark:text-slate-400">
                  保留工作区文件，撤回 {selectedEntry.removedTurnCount} 轮并把原提问填回输入框。
                </p>
              </button>

              <button
                type="button"
                disabled={busy || !matchedSnapshot}
                onClick={() => {
                  modeTouchedRef.current = true
                  setMode('rewind_with_workspace')
                }}
                className={`text-left rounded-xl border p-2.5 transition-all disabled:opacity-50 ${
                  !matchedSnapshot ? 'cursor-not-allowed' : 'cursor-pointer'
                } ${
                  mode === 'rewind_with_workspace' && matchedSnapshot
                    ? 'border-emerald-500 bg-white dark:bg-slate-900 ring-1 ring-emerald-500/50'
                    : 'border-slate-200 dark:border-slate-800 bg-white/60 dark:bg-slate-900/60 hover:border-slate-300 dark:hover:border-slate-700'
                }`}
              >
                <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-800 dark:text-slate-100">
                  <RotateCcw className="h-3.5 w-3.5 text-emerald-500 shrink-0" />
                  对话 + 文件快照
                </div>
                {loadingSnapshots ? (
                  <p className="mt-1 text-[10px] text-slate-400 flex items-center gap-1">
                    <Loader2 className="h-2.5 w-2.5 animate-spin" />
                    正在匹配快照…
                  </p>
                ) : matchedSnapshot ? (
                  <p className="mt-1 text-[10px] leading-snug text-emerald-700 dark:text-emerald-300 line-clamp-2">
                    还原至「{matchedSnapshot.label || '快照'}」（{formatSnapshotTime(matchedSnapshot.created_at)}
                    {typeof matchedSnapshot.summary?.changed_files === 'number'
                      ? ` · 变更 ${matchedSnapshot.summary.changed_files} 处`
                      : ''}
                    ）
                  </p>
                ) : (
                  <p className="mt-1 text-[10px] leading-snug text-slate-400">
                    该轮前暂无工作区快照。
                  </p>
                )}
              </button>

              <button
                type="button"
                disabled={busy}
                onClick={() => {
                  modeTouchedRef.current = true
                  setMode('safe_fork')
                }}
                className={`text-left rounded-xl border p-2.5 transition-all cursor-pointer disabled:opacity-50 ${
                  mode === 'safe_fork'
                    ? 'border-blue-500 bg-white dark:bg-slate-900 ring-1 ring-blue-500/50'
                    : 'border-slate-200 dark:border-slate-800 bg-white/60 dark:bg-slate-900/60 hover:border-slate-300 dark:hover:border-slate-700'
                }`}
              >
                <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-800 dark:text-slate-100">
                  <GitBranch className="h-3.5 w-3.5 text-blue-500 shrink-0" />
                  安全分叉（无损留底）
                </div>
                <p className="mt-1 text-[10px] leading-snug text-slate-500 dark:text-slate-400">
                  原完整对话保留在旧分支，从该轮前新建分支并填回原提问，随时可切回。
                </p>
              </button>
            </div>

            <div className="flex items-center justify-between gap-3 pt-1">
              <div className="text-[11px] text-slate-500 dark:text-slate-400 truncate">
                已选第 <span className="font-mono font-semibold text-slate-700 dark:text-slate-200">#{selectedEntry.turnIndex}</span> 轮
                {mode === 'safe_fork'
                  ? '（原分支无损保留）'
                  : `（将移除 ${selectedEntry.removedCount} 条消息 / ${selectedEntry.removedTurnCount} 轮）`}
              </div>
              <div className="flex items-center gap-2 shrink-0">
                <Button variant="outline" size="sm" disabled={busy} onClick={onClose}>
                  取消
                </Button>
                <Button
                  size="sm"
                  disabled={busy || (mode === 'rewind_with_workspace' && !matchedSnapshot)}
                  onClick={() => void handleConfirm()}
                  className={
                    mode === 'safe_fork'
                      ? 'bg-blue-600 hover:bg-blue-500 text-white'
                      : mode === 'rewind_with_workspace'
                        ? 'bg-emerald-600 hover:bg-emerald-500 text-white'
                        : 'bg-amber-600 hover:bg-amber-500 text-white'
                  }
                >
                  {busy && <Loader2 className="h-3.5 w-3.5 mr-1.5 animate-spin" />}
                  {confirmLabel}
                </Button>
              </div>
            </div>
          </div>
        )}
      </div>
    </div>,
    document.body,
  )
}
