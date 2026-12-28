import React, { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { Archive, Bug, Check, Copy, Download, Edit3, Eye, FlaskConical, FolderArchive, GitBranch, Layers, Loader2, MoreHorizontal, Play, RotateCcw, Sparkles, Trash2, Undo2 } from 'lucide-react'
import { downloadWithAuth } from '@/lib/auth'
import { formatMessageDiagnostics } from '@/lib/agent-diagnostics'
import { formatCacheDiagnostics } from '@/lib/cacheDiagnostics'
import { buildRewindTimeline } from '@/lib/rewind-timeline'
import { AuthenticatedImage } from '@/components/common/AuthenticatedImage'
import { InfoTooltip } from '@/components/ui/info-tooltip'
import { DEFAULT_MODEL_NAME } from '@/lib/defaults'
import { MarkdownView } from '@/components/common/MarkdownView'
import {
  applyQuestionFollowups, interactionsFromMetadata, lateAnswerMessage,
  type AgentQuestionAnswer, type AgentQuestionData, type AgentQuestionFollowup,
} from '@/lib/agent-questions'
import { AgentExecutionRun, buildAgentRunFromMessage } from './AgentMessageCards'
import { AgentPlanCard } from './AgentPlanCard'
import { AgentQuestionCard } from './AgentQuestionCard'
import { AgentSecureFormCard } from './AgentSecureFormCard'
import type { AgentSecureFormData } from '@/lib/agent-secure-forms'
import { BrowserActivityCard } from './BrowserActivityCard'
import { CitationPopoverBar } from './CitationPopoverBar'
import { isPreviewableArtifact, type PreviewableArtifactFile } from './ArtifactPreviewDrawer'
import { ConsentGateCard, type ApprovalDecisionOptions } from './ConsentGateCard'
import { McpActivityInbox } from './McpActivityInbox'
import type { BotSummary } from './drawer/types'
import type { ActiveRunSummary, ChatMessage, CitationItem, ResumableCheckpoint } from './types'

interface AgentChatMessagesProps {
  messages: ChatMessage[]
  bots: BotSummary[]
  activeBotId: string
  activeRun?: ActiveRunSummary
  modelName?: string
  containerWidthClass?: string
  lastAssistantMessageId?: string
  isBotBusy: boolean
  isStopping: boolean
  isClearingHistory: boolean
  isResolvingApproval: string | null
  submittingQuestionId: string | null
  submittingSecureFormId?: string | null
  copiedCodeId: string | null
  copyToClipboard: (text: string, id: string) => Promise<void>
  canDistillSkill?: boolean
  distillingMessageId?: string | null
  onDistillSkill?: (message: ChatMessage) => void
  distillingExperienceMessageId?: string | null
  onDistillExperience?: (message: ChatMessage) => void
  capturingEvalMessageId?: string | null
  onCaptureEvalCase?: (message: ChatMessage) => void
  getAttachmentIcon: (category?: string, type?: string) => ReactNode
  setPreviewImage: (image: { url: string; name: string }) => void
  onPreviewArtifact?: (file: PreviewableArtifactFile) => void
  onOpenCitationDoc?: (citation: CitationItem) => void
  onOpenLiveDesktop?: (sessionId: string) => void
  activeLiveSessionId?: string
  handleRegenerate: (messageId: string) => void
  onRewindToMessage?: (message: ChatMessage) => void
  onDeleteTurn?: (message: ChatMessage) => void
  rewindingMessageId?: string | null
  resumableCheckpoint?: ResumableCheckpoint | null
  onResumeCheckpoint?: (checkpoint: ResumableCheckpoint, messageId: string) => void
  onForkFromMessage?: (message: ChatMessage) => void
  forkingMessageId?: string | null
  handleExportAllFiles: () => void
  onOpenExtensions: (connectionId: string) => void
  onSelectBot?: (botId: string) => void
  handleApprovalDecision: (
    approvalId: string,
    decision: 'approve' | 'always' | 'reject',
    options?: ApprovalDecisionOptions,
  ) => void
  handleQuestionResponse: (
    question: AgentQuestionData,
    action: 'answer' | 'skip',
    body?: { answers: AgentQuestionAnswer[] },
  ) => Promise<boolean>
  handleSecureFormSubmit?: (
    form: AgentSecureFormData,
    action: 'submit' | 'cancel',
    values?: Record<string, string>,
  ) => Promise<boolean>
  handleSendMessage: (text: string, followup: AgentQuestionFollowup) => Promise<boolean>
  isActionMenuOpen?: boolean
  onToggleActionMenu?: (msgId: string | null) => void
  onEditAndResend?: (message: ChatMessage, nextContent: string, mode: 'rewind' | 'fork') => Promise<boolean>
  onOpenRewindTimeline?: (message: ChatMessage) => void
  onInlineEditStateChange?: (isEditing: boolean) => void
  isMetricsMenuOpen?: boolean
  onToggleMetricsMenu?: (msgId: string | null) => void
}

function formatCompactTokens(tokens: number): string {
  if (!Number.isFinite(tokens)) return '0'
  if (tokens >= 100_000) return `${Math.round(tokens / 1000)}k`
  if (tokens >= 10_000) return `${(tokens / 1000).toFixed(1)}k`
  return String(tokens)
}

// 渲染包含智能体名称/协同的用户发言气泡 (支持自然语言及 @ 智能体)
const renderUserContentWithMentions = (content: string, allBots: BotSummary[]) => {
  if (!content) return null
  // 过滤出有实际名字的智能体（长度>=2），按名称长度降序排列优先匹配长词
  const botNames = allBots
    .map((b) => b.name)
    .filter((n) => n && n.length >= 2)
    .sort((a, b) => b.length - a.length)

  if (botNames.length === 0) return content

  // 匹配 @智能体名称 或 直接出现的智能体名称
  const escaped = botNames.map((n) => n.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')
  const regex = new RegExp(`(@?(?:${escaped}))`, 'g')
  const parts = content.split(regex)

  return parts.map((part, i) => {
    const cleanName = part.startsWith('@') ? part.slice(1) : part
    const matchedBot = allBots.find((b) => b.name === cleanName)
    if (matchedBot && cleanName) {
      return (
        <span
          key={i}
          className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md font-bold text-blue-900 bg-white/95 dark:bg-slate-900/90 dark:text-blue-300 text-[11px] shadow-2xs mx-0.5 align-baseline"
        >
          <span>{matchedBot.avatar || '🤖'}</span>
          <span>{part.startsWith('@') ? part : `@${matchedBot.name}`}</span>
        </span>
      )
    }
    return <span key={i}>{part}</span>
  })
}

interface AgentMessageRowProps {
  msg: ChatMessage
  bots: BotSummary[]
  activeBotId: string
  activeRun?: ActiveRunSummary
  modelName?: string
  containerWidthClass?: string
  isLastAssistantMessage: boolean
  isBotBusy: boolean
  isStopping: boolean
  isClearingHistory: boolean
  isResolvingApproval: string | null
  submittingQuestionId: string | null
  submittingSecureFormId?: string | null
  copiedCodeId: string | null
  followupReplies: ChatMessage[]
  copyToClipboard: (text: string, id: string) => Promise<void>
  canDistillSkill?: boolean
  distillingMessageId?: string | null
  onDistillSkill?: (message: ChatMessage) => void
  distillingExperienceMessageId?: string | null
  onDistillExperience?: (message: ChatMessage) => void
  capturingEvalMessageId?: string | null
  onCaptureEvalCase?: (message: ChatMessage) => void
  getAttachmentIcon: (category?: string, type?: string) => ReactNode
  setPreviewImage: (image: { url: string; name: string }) => void
  onPreviewArtifact?: (file: PreviewableArtifactFile) => void
  onOpenCitationDoc?: (citation: CitationItem) => void
  onOpenLiveDesktop?: (sessionId: string) => void
  activeLiveSessionId?: string
  handleRegenerate: (messageId: string) => void
  onRewindToMessage?: (message: ChatMessage) => void
  onDeleteTurn?: (message: ChatMessage) => void
  rewindingMessageId?: string | null
  resumableCheckpoint?: ResumableCheckpoint | null
  onResumeCheckpoint?: (checkpoint: ResumableCheckpoint, messageId: string) => void
  onForkFromMessage?: (message: ChatMessage) => void
  forkingMessageId?: string | null
  handleExportAllFiles: () => void
  onOpenExtensions: (connectionId: string) => void
  onSelectBot?: (botId: string) => void
  handleApprovalDecision: (
    approvalId: string,
    decision: 'approve' | 'always' | 'reject',
    options?: ApprovalDecisionOptions,
  ) => void
  handleQuestionResponse: (
    question: AgentQuestionData,
    action: 'answer' | 'skip',
    body?: { answers: AgentQuestionAnswer[] },
  ) => Promise<boolean>
  handleSecureFormSubmit?: (
    form: AgentSecureFormData,
    action: 'submit' | 'cancel',
    values?: Record<string, string>,
  ) => Promise<boolean>
  handleSendMessage: (text: string, followup: AgentQuestionFollowup) => Promise<boolean>
  isActionMenuOpen?: boolean
  onToggleActionMenu?: (msgId: string | null) => void
  onEditAndResend?: (message: ChatMessage, nextContent: string, mode: 'rewind' | 'fork') => Promise<boolean>
  onOpenRewindTimeline?: (message: ChatMessage) => void
  isEditing?: boolean
  editDraft?: string
  editingModeBusy?: 'rewind' | 'fork' | null
  onStartEdit?: (message: ChatMessage) => void
  onEditDraftChange?: (value: string) => void
  onCancelEdit?: () => void
  onSubmitEdit?: (message: ChatMessage, mode: 'rewind' | 'fork') => void
  confirmActionKind?: 'rewind' | 'delete' | null
  onToggleConfirmAction?: (msgId: string, kind: 'rewind' | 'delete' | null) => void
  removedCount?: number
  removedTurnCount?: number
  turnMessageCount?: number
  isMetricsMenuOpen?: boolean
  onToggleMetricsMenu?: (msgId: string | null) => void
}

const AgentMessageRow = React.memo<AgentMessageRowProps>(({
  msg,
  bots,
  activeBotId,
  activeRun,
  modelName,
  containerWidthClass = 'max-w-4xl',
  isLastAssistantMessage,
  isBotBusy,
  isStopping,
  isClearingHistory,
  isResolvingApproval,
  submittingQuestionId,
  submittingSecureFormId = null,
  copiedCodeId,
  followupReplies,
  copyToClipboard,
  canDistillSkill = false,
  distillingMessageId = null,
  onDistillSkill,
  distillingExperienceMessageId = null,
  onDistillExperience,
  capturingEvalMessageId = null,
  onCaptureEvalCase,
  getAttachmentIcon,
  setPreviewImage,
  onPreviewArtifact,
  onOpenCitationDoc,
  onOpenLiveDesktop,
  activeLiveSessionId,
  onEditAndResend,
  onOpenRewindTimeline,
  isEditing = false,
  editDraft = '',
  editingModeBusy = null,
  onStartEdit,
  onEditDraftChange,
  onCancelEdit,
  onSubmitEdit,
  confirmActionKind = null,
  onToggleConfirmAction,
  removedCount = 1,
  removedTurnCount = 1,
  turnMessageCount = 1,
  handleRegenerate,
  onRewindToMessage,
  onDeleteTurn,
  rewindingMessageId = null,
  resumableCheckpoint = null,
  onResumeCheckpoint,
  onForkFromMessage,
  forkingMessageId = null,
  handleExportAllFiles,
  onOpenExtensions,
  onSelectBot,
  handleApprovalDecision,
  handleQuestionResponse,
  handleSecureFormSubmit,
  handleSendMessage,
  isActionMenuOpen = false,
  onToggleActionMenu,
  isMetricsMenuOpen = false,
  onToggleMetricsMenu,
}) => {
  if (msg.role === 'system') {
    const reason = (msg.metadata as Record<string, unknown> | undefined)?.reason
    const label = msg.content || (reason === 'idle_timeout' ? '距离上次对话已超时，已自动开启新话题' : '已开启新话题')
    return (
      <div
        data-chat-message
        data-message-id={msg.id}
        data-topic-boundary="true"
        role="separator"
        aria-label={label}
        className={`w-full ${containerWidthClass} mx-auto px-2 sm:px-4 my-2 flex items-center gap-3 text-[11px] text-slate-400 dark:text-slate-500 select-none`}
      >
        <div className="flex-1 h-px bg-slate-200 dark:bg-slate-800" />
        <span className="px-3 py-1 rounded-full bg-slate-100/90 dark:bg-slate-900 border border-slate-200/80 dark:border-slate-800 text-slate-500 dark:text-slate-400 font-medium">
          {label} · 已隔离上文与沙箱变量
        </span>
        <div className="flex-1 h-px bg-slate-200 dark:bg-slate-800" />
      </div>
    )
  }

  const editTextareaRef = useRef<HTMLTextAreaElement | null>(null)
  useEffect(() => {
    if (!isEditing) return
    const el = editTextareaRef.current
    if (!el) return
    el.focus()
    el.setSelectionRange(el.value.length, el.value.length)
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 260)}px`
  }, [isEditing])

  if (msg.role === 'user') {
    const canSubmitEdit =
      Boolean(editDraft.trim()) || Boolean(msg.attachments && msg.attachments.length > 0)
    const editBusy = Boolean(editingModeBusy)
    const actionsDisabled = isBotBusy || isClearingHistory || Boolean(rewindingMessageId) || editBusy
    const hasOpenPopover = confirmActionKind !== null

    return (
      /* 用户消息：无头像、无名字，纯粹极简右侧气泡，移动划过时才展示操作；支持原地编辑与轻量确认气泡 */
      <div
        data-chat-message
        data-message-id={msg.id}
        className={`flex flex-col items-end w-full ${containerWidthClass} mx-auto px-2 sm:px-4 group`}
      >
        <div
          className={`${isEditing ? 'w-full max-w-2xl 2xl:max-w-3xl bg-white dark:bg-slate-900 border-2 border-blue-500 text-slate-900 dark:text-slate-100' : 'max-w-2xl 2xl:max-w-3xl bg-blue-600 text-white'} p-3.5 rounded-2xl text-xs leading-relaxed shadow-sm text-left select-text whitespace-pre-wrap transition-colors`}
        >
          {/* 消息附带的文档/图片展示 */}
          {msg.attachments && msg.attachments.length > 0 && (
            <div className="mb-2 space-y-1.5 not-prose">
              {msg.attachments.map((att, attIdx) => (
                <div
                  key={att.id || attIdx}
                  className={`flex items-center gap-2.5 p-2 rounded-xl border ${isEditing ? 'bg-slate-100 dark:bg-slate-800 border-slate-200 dark:border-slate-700 text-slate-800 dark:text-slate-100' : 'bg-blue-700/70 border-blue-400/40 text-white'}`}
                >
                  {att.data_url || (att.category === 'image' && att.url) ? (
                    <AuthenticatedImage
                      src={att.data_url || att.url}
                      alt={att.name}
                      onClick={() => setPreviewImage({ url: att.url || att.data_url || '', name: att.name })}
                      className="w-10 h-10 object-cover rounded-lg border border-white/20 shrink-0 bg-black/10 cursor-zoom-in hover:opacity-85 hover:border-white/50 transition-all"
                      title="点击查看原图"
                    />
                  ) : (
                    <div className={`w-8 h-8 rounded-lg flex items-center justify-center shrink-0 ${isEditing ? 'bg-slate-200 dark:bg-slate-700' : 'bg-white/15'}`}>
                      {getAttachmentIcon(att.category, att.type)}
                    </div>
                  )}
                  <div className="flex-1 min-w-0">
                    <div className="text-xs font-semibold truncate" title={att.name}>
                      {att.name}
                    </div>
                    <div className={`text-[10px] truncate ${isEditing ? 'text-slate-500 dark:text-slate-400' : 'text-blue-200'}`}>
                      {att.type?.toUpperCase()} · {att.size_formatted || `${Math.round(att.size / 1024)} KB`}
                    </div>
                  </div>
                  {att.url && !isEditing && (
                    <button
                      type="button"
                      onClick={() => {
                        void downloadWithAuth(att.url!, att.name).catch((err) => {
                          console.error('Failed to download attachment:', err)
                        })
                      }}
                      className="p-1 rounded-lg hover:bg-white/20 text-white/80 hover:text-white transition-colors cursor-pointer"
                      title="查看或下载文件"
                    >
                      <Download className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>
              ))}
            </div>
          )}
          {msg.metadata?.command && (
            <div className={`mb-2 text-[11px] ${isEditing ? 'text-blue-600 dark:text-blue-400' : 'text-blue-100'}`} title={msg.metadata.command.version}>
              {msg.metadata.command.kind === 'skill' ? '技能包' : 'MCP 提示'} · {msg.metadata.command.name} · 版本 {msg.metadata.command.version.slice(0, 8)}
            </div>
          )}
          {isEditing ? (
            <div className="space-y-2.5 not-prose">
              <textarea
                ref={editTextareaRef}
                value={editDraft}
                disabled={editBusy}
                onChange={(e) => {
                  onEditDraftChange?.(e.target.value)
                  e.target.style.height = 'auto'
                  e.target.style.height = `${Math.min(e.target.scrollHeight, 260)}px`
                }}
                onKeyDown={(e) => {
                  if (e.nativeEvent.isComposing) return
                  if (e.key === 'Escape') {
                    e.preventDefault()
                    e.stopPropagation()
                    if (!editBusy) onCancelEdit?.()
                    return
                  }
                  if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
                    e.preventDefault()
                    e.stopPropagation()
                    if (canSubmitEdit && !actionsDisabled) {
                      onSubmitEdit?.(msg, 'rewind')
                    }
                  }
                }}
                rows={2}
                placeholder="修改你的提问内容…"
                className="w-full resize-none rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-950 px-3 py-2 text-xs leading-relaxed text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/40"
              />
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-[10px] text-slate-400">
                  改写会覆盖此轮及之后的 {removedCount} 条消息 · 分叉会保留原对话（Cmd/Ctrl+Enter 改写重发，Esc 取消）
                </span>
                <div className="flex items-center gap-1.5 ml-auto">
                  <button
                    type="button"
                    disabled={editBusy}
                    onClick={() => onCancelEdit?.()}
                    className="px-2.5 py-1 rounded-lg border border-slate-200 dark:border-slate-700 text-[11px] font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors cursor-pointer disabled:opacity-50"
                  >
                    取消
                  </button>
                  <button
                    type="button"
                    disabled={!canSubmitEdit || isBotBusy || isClearingHistory || editBusy}
                    onClick={() => onSubmitEdit?.(msg, 'fork')}
                    className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-blue-200 dark:border-blue-800 bg-blue-50 dark:bg-blue-950/40 text-[11px] font-medium text-blue-700 dark:text-blue-300 hover:bg-blue-100 dark:hover:bg-blue-900/50 transition-colors cursor-pointer disabled:opacity-50"
                    title="保留当前完整对话在原分支，新建分支并用新内容重发"
                  >
                    {editingModeBusy === 'fork' ? (
                      <Loader2 className="h-3 w-3 animate-spin" />
                    ) : (
                      <GitBranch className="h-3 w-3" />
                    )}
                    分叉重发
                  </button>
                  <button
                    type="button"
                    disabled={!canSubmitEdit || isBotBusy || isClearingHistory || editBusy}
                    onClick={() => onSubmitEdit?.(msg, 'rewind')}
                    className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-blue-600 hover:bg-blue-500 text-[11px] font-medium text-white transition-colors cursor-pointer disabled:opacity-50"
                  >
                    {editingModeBusy === 'rewind' && <Loader2 className="h-3 w-3 animate-spin" />}
                    改写并重发
                  </button>
                </div>
              </div>
            </div>
          ) : (
            renderUserContentWithMentions(msg.content, bots)
          )}
        </div>

        {/* ChatGPT 风格 Hover/Focus 悬浮操作栏：默认隐藏不占界面，鼠标划过或键盘聚焦时平滑淡入；触屏设备或确认气泡展开时常显 */}
        {!isEditing && (
          <div className={`flex items-center gap-1.5 mt-1 mr-1 text-[11px] text-slate-400 ${hasOpenPopover ? 'opacity-100' : 'opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 focus-within:opacity-100 [@media(hover:none)]:opacity-100'} transition-opacity duration-150 select-none`}>
            {msg.timestamp && (
              <span className="text-[10px] text-slate-400/70 mr-1 font-mono">
                {new Date(msg.timestamp).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}
              </span>
            )}
            <button
              type="button"
              onClick={() => copyToClipboard(msg.content, `${msg.id}-user-copy`)}
              className="p-1 rounded-md hover:bg-slate-200/60 dark:hover:bg-slate-800 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 transition-colors cursor-pointer"
              title="复制消息内容"
            >
              {copiedCodeId === `${msg.id}-user-copy` ? (
                <Check className="h-3.5 w-3.5 text-emerald-500" />
              ) : (
                <Copy className="h-3.5 w-3.5" />
              )}
            </button>
            {onEditAndResend && onStartEdit && (
              <button
                type="button"
                disabled={actionsDisabled}
                onClick={() => onStartEdit(msg)}
                className="p-1 rounded-md hover:bg-slate-200/60 dark:hover:bg-slate-800 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 transition-colors cursor-pointer disabled:opacity-50"
                title="原地编辑并重发"
              >
                <Edit3 className="h-3.5 w-3.5" />
              </button>
            )}
            {onRewindToMessage && (
              <button
                type="button"
                disabled={actionsDisabled}
                onClick={(e) => {
                  e.stopPropagation()
                  onToggleConfirmAction?.(msg.id, confirmActionKind === 'rewind' ? null : 'rewind')
                }}
                className={`p-1 rounded-md hover:bg-slate-200/60 dark:hover:bg-slate-800 transition-colors cursor-pointer disabled:opacity-50 ${confirmActionKind === 'rewind' ? 'bg-amber-100/80 dark:bg-amber-950/50 text-amber-600 dark:text-amber-400' : 'text-slate-400 hover:text-amber-600 dark:hover:text-amber-400'}`}
                title="回退到此处…"
              >
                {rewindingMessageId === msg.id ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin text-amber-500" />
                ) : (
                  <Undo2 className="h-3.5 w-3.5" />
                )}
              </button>
            )}
            {onDeleteTurn && (
              <button
                type="button"
                disabled={actionsDisabled}
                onClick={(e) => {
                  e.stopPropagation()
                  onToggleConfirmAction?.(msg.id, confirmActionKind === 'delete' ? null : 'delete')
                }}
                className={`p-1 rounded-md hover:bg-slate-200/60 dark:hover:bg-slate-800 transition-colors cursor-pointer disabled:opacity-50 ${confirmActionKind === 'delete' ? 'bg-rose-100/80 dark:bg-rose-950/50 text-rose-600 dark:text-rose-400' : 'text-slate-400 hover:text-rose-600 dark:hover:text-rose-400'}`}
                title="仅删除这一轮问答…"
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        )}

        {/* 轻量确认气泡：防误点即删，清晰告知影响范围 */}
        {!isEditing && confirmActionKind === 'rewind' && onRewindToMessage && (
          <div
            onClick={(e) => e.stopPropagation()}
            className="mt-1.5 mr-1 max-w-md rounded-xl border border-amber-200 dark:border-amber-800/80 bg-white dark:bg-slate-900 shadow-lg px-3 py-2.5 text-[11px] text-slate-700 dark:text-slate-200 space-y-2"
          >
            <p className="leading-snug">
              将移除此轮及之后的 <span className="font-semibold text-amber-600 dark:text-amber-400">{removedCount}</span> 条消息（共 <span className="font-semibold">{removedTurnCount}</span> 轮），原提问填回输入框。
            </p>
            <div className="flex flex-wrap items-center justify-end gap-1.5">
              <button
                type="button"
                onClick={() => onToggleConfirmAction?.(msg.id, null)}
                className="px-2 py-1 rounded-lg border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors cursor-pointer"
              >
                取消
              </button>
              {onOpenRewindTimeline && (
                <button
                  type="button"
                  onClick={() => {
                    onToggleConfirmAction?.(msg.id, null)
                    onOpenRewindTimeline(msg)
                  }}
                  className="px-2 py-1 rounded-lg border border-blue-200 dark:border-blue-800 bg-blue-50 dark:bg-blue-950/40 text-blue-700 dark:text-blue-300 hover:bg-blue-100 dark:hover:bg-blue-900/50 transition-colors cursor-pointer"
                >
                  选择快照 / 安全分叉…
                </button>
              )}
              <button
                type="button"
                disabled={actionsDisabled}
                onClick={() => {
                  onToggleConfirmAction?.(msg.id, null)
                  onRewindToMessage(msg)
                }}
                className="px-2 py-1 rounded-lg bg-amber-600 hover:bg-amber-500 text-white font-medium transition-colors cursor-pointer disabled:opacity-50"
              >
                回退对话
              </button>
            </div>
          </div>
        )}

        {!isEditing && confirmActionKind === 'delete' && onDeleteTurn && (
          <div
            onClick={(e) => e.stopPropagation()}
            className="mt-1.5 mr-1 max-w-sm rounded-xl border border-rose-200 dark:border-rose-800/80 bg-white dark:bg-slate-900 shadow-lg px-3 py-2.5 text-[11px] text-slate-700 dark:text-slate-200 space-y-2"
          >
            <p className="leading-snug">
              仅移除这 1 轮问答（共 <span className="font-semibold text-rose-600 dark:text-rose-400">{turnMessageCount}</span> 条消息），前后上下文保留。
            </p>
            <div className="flex items-center justify-end gap-1.5">
              <button
                type="button"
                onClick={() => onToggleConfirmAction?.(msg.id, null)}
                className="px-2 py-1 rounded-lg border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors cursor-pointer"
              >
                取消
              </button>
              <button
                type="button"
                disabled={actionsDisabled}
                onClick={() => {
                  onToggleConfirmAction?.(msg.id, null)
                  onDeleteTurn(msg)
                }}
                className="px-2 py-1 rounded-lg bg-rose-600 hover:bg-rose-500 text-white font-medium transition-colors cursor-pointer disabled:opacity-50"
              >
                确认删除
              </button>
            </div>
          </div>
        )}
      </div>
    )
  }

  const resolvedElapsed =
    msg.elapsedSeconds ??
    (typeof msg.metadata?.metrics?.elapsed_seconds === 'number'
      ? msg.metadata.metrics.elapsed_seconds
      : undefined)

  const run = buildAgentRunFromMessage({
    thought: msg.thought,
    codeBlocks: msg.codeBlocks,
    executionLogs: msg.executionLogs,
    toolCalls: msg.toolCalls,
    metadata: msg.metadata,
    orchestrations: msg.orchestrations || msg.metadata?.orchestrations,
    isStreaming: msg.isStreaming,
    streamStatus: msg.streamStatus,
    currentStep: msg.currentStep,
    elapsedSeconds: resolvedElapsed,
  })

  const hasExecutionRun = Boolean(
    run.planning ||
      run.steps.length > 0 ||
      run.verification ||
      (run.orchestrations && run.orchestrations.length > 0) ||
      (msg.thought && msg.thought.trim())
  )

  const planItems = msg.plan && msg.plan.length > 0 ? msg.plan : (msg.metadata?.plan || [])

  return (
    /* 智能体消息：无头像、无名字，全宽优雅自适应阅读流 */
    <div
      data-chat-message
      className={`w-full ${containerWidthClass} mx-auto px-2 sm:px-4 space-y-1.5 text-left min-w-0 group`}
    >
      {/* 复杂任务实时清单卡片 */}
      {planItems.length > 0 && (
        <AgentPlanCard key={msg.id} todos={planItems} isStreaming={Boolean(msg.isStreaming)} />
      )}

      {/* 会话内嵌执行轨迹 (第一级概览 + 第二级步骤 + 第三级技术按需展开) */}
      {hasExecutionRun && (
        <AgentExecutionRun
          run={run}
          isStreaming={Boolean(msg.isStreaming && msg.streamStatus !== 'answering')}
          currentStreamingStep={msg.currentStep || 1}
          streamingStage={
            msg.streamStatus === 'thinking'
              ? 'thinking'
              : msg.streamStatus === 'coding'
              ? 'coding'
              : 'executing'
          }
          startTime={msg.startTime}
          activeBotId={activeBotId}
          onSelectBot={onSelectBot}
          onCopyText={copyToClipboard}
          copiedId={copiedCodeId}
        />
      )}

      {msg.isStreaming && activeBotId && activeRun?.status === 'running' && activeRun.run_id && !activeRun.run_id.startsWith('run-ast-') && (
        <McpActivityInbox key={activeRun.run_id} botId={activeBotId} runId={activeRun.run_id} />
      )}

      {/* 浏览器沙箱实时/历史活动轨迹 */}
      {msg.browserEvents && msg.browserEvents.length > 0 && (
        <BrowserActivityCard
          events={msg.browserEvents}
          activeBotId={activeBotId}
          isStreaming={msg.isStreaming}
          activeLiveSessionId={activeLiveSessionId}
          onPreviewImage={setPreviewImage}
          onOpenLiveDesktop={onOpenLiveDesktop}
        />
      )}

      {/* 人机协同高危操作安全门禁卡片 (Consent Gate) */}
      {msg.pendingApproval && (
        <ConsentGateCard
          approval={msg.pendingApproval}
          activeBotId={activeBotId}
          onOpenExtensions={onOpenExtensions}
          onOpenLiveDesktop={onOpenLiveDesktop}
          onDecide={(decision, options) => handleApprovalDecision(msg.pendingApproval!.approval_id, decision, options)}
          isResolving={isStopping || isClearingHistory || isResolvingApproval === msg.pendingApproval.approval_id}
        />
      )}

      {applyQuestionFollowups(
        msg.questionCards ?? interactionsFromMetadata(msg.metadata),
        msg.metadata?.persisted_message_id || msg.id,
        followupReplies,
      ).map((question) => (
        <AgentQuestionCard
          key={question.question_id}
          question={question}
          onSubmit={(answers) => void handleQuestionResponse(question, 'answer', { answers })}
          onSkip={() => void handleQuestionResponse(question, 'skip')}
          onAnswerLater={(answers) => handleSendMessage(lateAnswerMessage(question.questions, answers), {
            message_id: msg.metadata?.persisted_message_id || msg.id, question_id: question.question_id, answers,
          })}
          canAnswerLater={!isBotBusy && !isClearingHistory && isLastAssistantMessage}
          isSubmitting={isStopping || isClearingHistory || submittingQuestionId === question.question_id}
        />
      ))}

      {(msg.secureFormCards ?? []).map((form) => (
        <AgentSecureFormCard
          key={form.form_id}
          form={form}
          onSubmit={handleSecureFormSubmit ? (values) => handleSecureFormSubmit(form, 'submit', values) : undefined}
          onCancel={handleSecureFormSubmit ? () => handleSecureFormSubmit(form, 'cancel') : undefined}
          isSubmitting={isStopping || isClearingHistory || submittingSecureFormId === form.form_id}
        />
      ))}

      {/* 最终业务回复正文 */}
      {(msg.content || msg.streamStatus === 'answering') && (
        <div className="min-w-0 max-w-full">
          <div className="p-4 rounded-2xl bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 text-xs leading-relaxed text-slate-800 dark:text-slate-100 shadow-xs relative min-w-0 max-w-full">
            {msg.content ? (
              <div className="relative">
                <MarkdownView content={msg.content} isStreaming={Boolean(msg.isStreaming)} />
                {msg.isStreaming && msg.streamStatus === 'answering' && (
                  <span className="inline-block w-2 h-4 bg-blue-500 dark:bg-blue-400 animate-pulse ml-1 align-middle rounded-xs" />
                )}
              </div>
            ) : (
              <div className="flex items-center gap-2 text-slate-400 text-xs py-1">
                <Sparkles className="h-3.5 w-3.5 animate-spin text-blue-500" />
                <span>正在流式组织最终专业回复...</span>
              </div>
            )}

            {/* 知识库来源引用气泡条 */}
            <CitationPopoverBar
              citations={msg.citations}
              content={msg.content}
              citationAudit={msg.citationAudit || msg.metadata?.citation_audit}
              onOpenSourceDoc={onOpenCitationDoc}
            />

            {/* 产出物与生成文件一键下载中心 (Artifacts & Output Files Hub) */}
            {msg.attachments && msg.attachments.length > 0 && (
              <div className="mt-3.5 pt-3 border-t border-slate-100 dark:border-slate-800/80 not-prose">
                <div className="flex items-center justify-between mb-2">
                  <div className="flex items-center gap-1.5 text-[11px] font-semibold text-slate-700 dark:text-slate-300">
                    <FolderArchive className="h-3.5 w-3.5 text-blue-600 dark:text-blue-400" />
                    <span>本次生成产出物 ({msg.attachments.length})</span>
                  </div>
                  {msg.attachments.length > 1 && (
                    <button
                      type="button"
                      onClick={handleExportAllFiles}
                      className="text-[10px] text-blue-600 dark:text-blue-400 hover:underline flex items-center gap-1 cursor-pointer"
                      title="打包下载全部生成文件为 ZIP"
                    >
                      <Archive className="h-3 w-3" />
                      <span>打包下载全部 (.zip)</span>
                    </button>
                  )}
                </div>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                  {msg.attachments.map((att, attIdx) => {
                    const dlUrl = att.url
                      ? att.url.includes('?')
                        ? `${att.url}&download=true`
                        : `${att.url}?download=true`
                      : ''
                    return (
                      <div
                        key={att.id || attIdx}
                        className="flex items-center justify-between gap-2.5 p-2.5 rounded-xl bg-slate-50/90 dark:bg-slate-950/70 border border-slate-200 dark:border-slate-800 hover:border-blue-300 dark:hover:border-blue-700 transition-all group/att shadow-2xs"
                      >
                        <div className="flex items-center gap-2.5 min-w-0 flex-1">
                          <div className="w-8 h-8 rounded-lg bg-blue-100/70 dark:bg-blue-950/80 border border-blue-200 dark:border-blue-800 flex items-center justify-center shrink-0">
                            {getAttachmentIcon(att.category, att.type)}
                          </div>
                          <div className="min-w-0 flex-1">
                            <div className="text-xs font-semibold text-slate-800 dark:text-slate-200 truncate" title={att.name}>
                              {att.name}
                            </div>
                            <div className="text-[10px] text-slate-400 flex items-center gap-1.5 mt-0.5 font-mono">
                              <span>{att.type?.toUpperCase()}</span>
                              <span>·</span>
                              <span>{att.size_formatted || `${Math.round(att.size / 1024)} KB`}</span>
                            </div>
                          </div>
                        </div>
                        <div className="flex items-center gap-1 shrink-0">
                          {att.url && isPreviewableArtifact(att.name, att.type, att.category) && (
                            <button
                              type="button"
                              onClick={() => {
                                if (att.category === 'image' && !onPreviewArtifact) {
                                  setPreviewImage({ url: att.url || att.data_url || '', name: att.name })
                                } else if (onPreviewArtifact) {
                                  onPreviewArtifact({
                                    url: att.url || att.data_url || '',
                                    name: att.name,
                                    type: att.type,
                                    category: att.category,
                                    size_formatted: att.size_formatted,
                                  })
                                } else {
                                  setPreviewImage({ url: att.url || att.data_url || '', name: att.name })
                                }
                              }}
                              className="p-1.5 rounded-lg hover:bg-slate-200 dark:hover:bg-slate-800 text-slate-500 hover:text-blue-600 transition-colors cursor-pointer"
                              title="在线预览"
                            >
                              <Eye className="h-3.5 w-3.5" />
                            </button>
                          )}
                          {dlUrl && (
                            <button
                              type="button"
                              onClick={() => {
                                void downloadWithAuth(dlUrl, att.name).catch((err) => {
                                  console.error('Failed to download attachment:', err)
                                })
                              }}
                              className="flex items-center gap-1 px-2.5 py-1 rounded-lg bg-blue-600 hover:bg-blue-500 text-white text-[11px] font-medium shadow-xs transition-colors cursor-pointer"
                              title="点击立即下载该文件"
                            >
                              <Download className="h-3 w-3" />
                              <span>下载</span>
                            </button>
                          )}
                        </div>
                      </div>
                    )
                  })}
                </div>
              </div>
            )}
          </div>

          {/* ChatGPT 风格底部操作栏：默认隐藏，鼠标移动到消息或键盘聚焦时才显示；出错或已中断消息常显以便一键复制定位 */}
          {!msg.isStreaming && (msg.content || msg.streamStatus === 'error' || Boolean(msg.metadata?.interrupted) || (msg.codeBlocks?.length ?? 0) > 0 || (msg.browserEvents?.length ?? 0) > 0 || Boolean(msg.thought)) && (() => {
            const activeBotName = bots.find((b) => b.id === activeBotId)?.name
            const diagRunId =
              (typeof msg.metadata?.run_id === 'string' && msg.metadata.run_id) ||
              (isLastAssistantMessage && activeRun?.bot_id === activeBotId ? activeRun.run_id : undefined)
            const diagText = formatMessageDiagnostics({
              botId: activeBotId,
              botName: activeBotName,
              messageId: msg.id,
              persistedMessageId: msg.metadata?.persisted_message_id,
              runId: diagRunId,
              model: msg.metadata?.metrics?.model || modelName,
              timestamp: msg.timestamp,
              streamStatus: msg.streamStatus,
            })
            const isErrorTurn = msg.streamStatus === 'error'
            const isInterruptedTurn = Boolean(msg.metadata?.interrupted)
            const showDiagnosticsProminently = isErrorTurn || isInterruptedTurn
            const isActionBusy =
              distillingMessageId === msg.id ||
              distillingExperienceMessageId === msg.id ||
              forkingMessageId === msg.id ||
              capturingEvalMessageId === msg.id
            const canShowDistillSkill = Boolean(
              canDistillSkill &&
                onDistillSkill &&
                ((msg.codeBlocks?.length || 0) > 0 || (msg.metadata?.metrics?.code_executions ?? 0) > 0 || msg.content.length >= 40),
            )
            const canShowDistillExperience = Boolean(onDistillExperience && msg.content.length >= 20)
            const hasMoreActions = Boolean(
              canShowDistillExperience ||
                canShowDistillSkill ||
                onForkFromMessage ||
                onCaptureEvalCase ||
                !showDiagnosticsProminently,
            )
            return (
            <div className={`@container flex items-center justify-between gap-2 text-[11px] text-slate-400 select-none mt-1.5 px-1 transition-opacity duration-150 ${showDiagnosticsProminently || isActionMenuOpen || isMetricsMenuOpen ? 'opacity-100' : 'opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 focus-within:opacity-100 [@media(hover:none)]:opacity-100'}`}>
              <div className="flex items-center gap-1">
                {msg.content && (
                <button
                  type="button"
                  onClick={() => copyToClipboard(msg.content, `${msg.id}-answer`)}
                  className="p-1 rounded-md hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 transition-colors cursor-pointer"
                  title="复制回答"
                >
                  {copiedCodeId === `${msg.id}-answer` ? (
                    <span className="flex items-center gap-1 text-emerald-600 font-medium text-[10px]">
                      <Check className="h-3.5 w-3.5 text-emerald-500" />
                      <span>已复制</span>
                    </span>
                  ) : (
                    <Copy className="h-3.5 w-3.5" />
                  )}
                </button>
                )}

                {showDiagnosticsProminently && (
                  <button
                    type="button"
                    onClick={() => copyToClipboard(diagText, `${msg.id}-diag`)}
                    className={`flex items-center gap-1 rounded-md px-1.5 py-1 transition-colors cursor-pointer ${
                      isErrorTurn
                        ? 'bg-rose-50 text-rose-600 hover:bg-rose-100 dark:bg-rose-950/40 dark:text-rose-300 dark:hover:bg-rose-900/50'
                        : 'bg-amber-50 text-amber-700 hover:bg-amber-100 dark:bg-amber-950/40 dark:text-amber-300 dark:hover:bg-amber-900/50'
                    }`}
                    title={`复制排障定位信息：${diagText}`}
                  >
                    {copiedCodeId === `${msg.id}-diag` ? (
                      <span className="flex items-center gap-1 text-emerald-600 font-medium text-[10px]">
                        <Check className="h-3.5 w-3.5 text-emerald-500" />
                        <span>已复制定位</span>
                      </span>
                    ) : (
                      <>
                        <Bug className="h-3.5 w-3.5" />
                        <span className="text-[10px] font-medium">复制排障定位</span>
                      </>
                    )}
                  </button>
                )}

                {isLastAssistantMessage && (msg.metadata?.interrupted || isErrorTurn)
                  && resumableCheckpoint
                  && resumableCheckpoint.side_effect_safe
                  && resumableCheckpoint.status === 'active'
                  && (!diagRunId || resumableCheckpoint.run_id === diagRunId)
                  && onResumeCheckpoint && (
                  <button
                    type="button"
                    onClick={() => onResumeCheckpoint(resumableCheckpoint, msg.id)}
                    disabled={isBotBusy || isClearingHistory}
                    className="flex items-center gap-1 rounded-md px-1.5 py-1 bg-emerald-50 text-emerald-700 hover:bg-emerald-100 dark:bg-emerald-950/40 dark:text-emerald-300 dark:hover:bg-emerald-900/50 transition-colors cursor-pointer disabled:opacity-50"
                    title={
                      resumableCheckpoint.resume_action === 'AUTO_AT' && resumableCheckpoint.resume_at
                        ? `命中限流，系统将在冷却后自动续跑；也可点此立即从第 ${resumableCheckpoint.step_number} 步继续`
                        : `从安全检查点第 ${resumableCheckpoint.step_number} 步继续执行`
                    }
                  >
                    <Play className="h-3 w-3" />
                    <span className="text-[10px] font-medium">
                      {resumableCheckpoint.resume_action === 'AUTO_AT' && resumableCheckpoint.resume_at
                        ? `冷却自动续跑 · 立即从第 ${resumableCheckpoint.step_number} 步继续`
                        : `从第 ${resumableCheckpoint.step_number} 步继续`}
                    </span>
                  </button>
                )}

                {isLastAssistantMessage && <button
                  type="button"
                  onClick={() => handleRegenerate(msg.id)}
                  disabled={isBotBusy || isClearingHistory}
                  className={
                    msg.metadata?.interrupted || isErrorTurn
                      ? 'flex items-center gap-1 rounded-md px-1.5 py-1 bg-amber-50 text-amber-700 hover:bg-amber-100 dark:bg-amber-950/40 dark:text-amber-300 dark:hover:bg-amber-900/50 transition-colors cursor-pointer disabled:opacity-50'
                      : 'p-1 rounded-md hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 transition-colors cursor-pointer'
                  }
                  title={msg.metadata?.interrupted || isErrorTurn ? '重新执行该任务' : '重新生成回答'}
                >
                  <RotateCcw className="h-3.5 w-3.5" />
                  {(msg.metadata?.interrupted || isErrorTurn) && (
                    <span className="text-[10px] font-medium">重试</span>
                  )}
                </button>}

                {/* 宽容器下直接平铺次级操作图标，保持与 Wave 2 前一致的快捷体验 */}
                <div className="hidden @xl:inline-flex items-center gap-1">
                  {!showDiagnosticsProminently && (
                    <button
                      type="button"
                      onClick={() => copyToClipboard(diagText, `${msg.id}-diag`)}
                      className="flex items-center gap-1 rounded-md px-1.5 py-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200 transition-colors cursor-pointer"
                      title={`复制排障定位信息：${diagText}`}
                    >
                      {copiedCodeId === `${msg.id}-diag` ? (
                        <span className="flex items-center gap-1 text-emerald-600 font-medium text-[10px]">
                          <Check className="h-3.5 w-3.5 text-emerald-500" />
                          <span>已复制定位</span>
                        </span>
                      ) : (
                        <Bug className="h-3.5 w-3.5" />
                      )}
                    </button>
                  )}

                  {canShowDistillSkill && onDistillSkill && (
                    <button
                      type="button"
                      onClick={() => onDistillSkill(msg)}
                      disabled={distillingMessageId === msg.id}
                      className="p-1 rounded-md hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-400 hover:text-amber-600 dark:hover:text-amber-400 transition-colors cursor-pointer disabled:opacity-50"
                      title="沉淀为脚本技能草案"
                    >
                      {distillingMessageId === msg.id ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin text-amber-500" />
                      ) : (
                        <Sparkles className="h-3.5 w-3.5" />
                      )}
                    </button>
                  )}

                  {canShowDistillExperience && onDistillExperience && (
                    <button
                      type="button"
                      onClick={() => onDistillExperience(msg)}
                      disabled={distillingExperienceMessageId === msg.id}
                      className="p-1 rounded-md hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-400 hover:text-indigo-600 dark:hover:text-indigo-400 transition-colors cursor-pointer disabled:opacity-50"
                      title="沉淀经验到三库（记忆 / 准则 / 知识库）"
                    >
                      {distillingExperienceMessageId === msg.id ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin text-indigo-500" />
                      ) : (
                        <Layers className="h-3.5 w-3.5" />
                      )}
                    </button>
                  )}

                  {onForkFromMessage && (
                    <button
                      type="button"
                      onClick={() => onForkFromMessage(msg)}
                      disabled={isBotBusy || isClearingHistory || forkingMessageId === msg.id}
                      className="p-1 rounded-md hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-400 hover:text-indigo-600 dark:hover:text-indigo-400 transition-colors cursor-pointer disabled:opacity-50"
                      title="从此处无损分叉新分支"
                    >
                      {forkingMessageId === msg.id ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin text-indigo-500" />
                      ) : (
                        <GitBranch className="h-3.5 w-3.5" />
                      )}
                    </button>
                  )}

                  {onCaptureEvalCase && (
                    <button
                      type="button"
                      onClick={() => onCaptureEvalCase(msg)}
                      disabled={capturingEvalMessageId === msg.id}
                      className="p-1 rounded-md hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-400 hover:text-emerald-600 dark:hover:text-emerald-400 transition-colors cursor-pointer disabled:opacity-50"
                      title="收录为评测回放用例"
                    >
                      {capturingEvalMessageId === msg.id ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin text-emerald-500" />
                      ) : (
                        <FlaskConical className="h-3.5 w-3.5" />
                      )}
                    </button>
                  )}
                </div>

                {/* 窄窗口/移动端下收纳进更多操作菜单 */}
                {hasMoreActions && onToggleActionMenu && (
                  <div className="relative @xl:hidden">
                    <button
                      type="button"
                      aria-label="更多消息操作"
                      aria-expanded={isActionMenuOpen}
                      onClick={(e) => {
                        e.stopPropagation()
                        onToggleActionMenu(isActionMenuOpen ? null : msg.id)
                      }}
                      className={`p-1 rounded-md transition-colors cursor-pointer ${
                        isActionMenuOpen
                          ? 'bg-slate-200/80 text-slate-700 dark:bg-slate-700 dark:text-slate-100'
                          : 'hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-400 hover:text-slate-700 dark:hover:text-slate-200'
                      }`}
                      title="更多操作（记住经验、沉淀技能、分叉、评测、排障）"
                    >
                      {isActionBusy ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin text-blue-500" />
                      ) : (
                        <MoreHorizontal className="h-3.5 w-3.5" />
                      )}
                    </button>

                    {isActionMenuOpen && (
                      <div
                        role="menu"
                        onClick={(e) => e.stopPropagation()}
                        className="absolute bottom-full left-0 z-30 mb-1.5 w-48 rounded-xl border border-slate-200 bg-white p-1 shadow-xl text-xs text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
                      >
                        {canShowDistillExperience && onDistillExperience && (
                          <button
                            type="button"
                            role="menuitem"
                            disabled={distillingExperienceMessageId === msg.id}
                            onClick={() => {
                              onToggleActionMenu(null)
                              onDistillExperience(msg)
                            }}
                            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50 cursor-pointer"
                          >
                            <Layers className="h-3.5 w-3.5 text-indigo-500 shrink-0" />
                            <span>记住这次经验</span>
                          </button>
                        )}
                        {canShowDistillSkill && onDistillSkill && (
                          <button
                            type="button"
                            role="menuitem"
                            disabled={distillingMessageId === msg.id}
                            onClick={() => {
                              onToggleActionMenu(null)
                              onDistillSkill(msg)
                            }}
                            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50 cursor-pointer"
                          >
                            <Sparkles className="h-3.5 w-3.5 text-amber-500 shrink-0" />
                            <span>沉淀为脚本技能</span>
                          </button>
                        )}
                        {onForkFromMessage && (
                          <button
                            type="button"
                            role="menuitem"
                            disabled={isBotBusy || isClearingHistory || forkingMessageId === msg.id}
                            onClick={() => {
                              onToggleActionMenu(null)
                              onForkFromMessage(msg)
                            }}
                            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50 cursor-pointer"
                          >
                            <GitBranch className="h-3.5 w-3.5 text-indigo-500 shrink-0" />
                            <span>从此处分叉对话</span>
                          </button>
                        )}
                        {onCaptureEvalCase && (
                          <button
                            type="button"
                            role="menuitem"
                            disabled={capturingEvalMessageId === msg.id}
                            onClick={() => {
                              onToggleActionMenu(null)
                              onCaptureEvalCase(msg)
                            }}
                            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50 cursor-pointer"
                          >
                            <FlaskConical className="h-3.5 w-3.5 text-emerald-500 shrink-0" />
                            <span>收录为评测用例</span>
                          </button>
                        )}
                        {!showDiagnosticsProminently && (
                          <button
                            type="button"
                            role="menuitem"
                            onClick={() => {
                              onToggleActionMenu(null)
                              copyToClipboard(diagText, `${msg.id}-diag`)
                            }}
                            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
                          >
                            <Bug className="h-3.5 w-3.5 text-slate-400 shrink-0" />
                            <span>复制排障定位</span>
                          </button>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </div>

              {msg.metadata?.metrics ? (() => {
                const m = msg.metadata.metrics
                const diag = formatCacheDiagnostics(m)
                const usage = (m.context_usage?.context_window ?? 0) > 0 ? m.context_usage! : null
                const usagePct = usage ? Math.min(100, Math.round((usage.ratio || 0) * 100)) : 0
                const usageTone = usagePct >= 85
                  ? 'bg-rose-50 dark:bg-rose-950/60 text-rose-600 dark:text-rose-400 hover:bg-rose-100/80 dark:hover:bg-rose-900/60'
                  : usagePct >= 70
                    ? 'bg-amber-50 dark:bg-amber-950/60 text-amber-600 dark:text-amber-400 hover:bg-amber-100/80 dark:hover:bg-amber-900/60'
                    : 'bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400 hover:bg-slate-200/80 dark:hover:bg-slate-700/80'
                const elapsedRows: Array<{ label: string; value: string }> = [
                  { label: '总耗时', value: `${m.elapsed_seconds}s` },
                ]
                if (typeof m.ttft_ms === 'number') elapsedRows.push({ label: '首字延迟 (TTFT)', value: `${m.ttft_ms}ms` })
                if (typeof m.llm_seconds === 'number' && m.llm_seconds > 0) elapsedRows.push({ label: '模型推理耗时', value: `${m.llm_seconds}s` })
                if (typeof m.tool_seconds === 'number' && m.tool_seconds > 0) elapsedRows.push({ label: '工具调用耗时', value: `${m.tool_seconds}s` })
                if (Array.isArray(m.steps) && m.steps.length > 0) elapsedRows.push({ label: '执行步数', value: `共 ${m.steps.length} 步` })
                const tokenRows: Array<{ label: string; value: string }> = [
                  { label: '输入 Token', value: String(m.input_tokens) },
                  { label: '输出 Token', value: String(m.output_tokens) },
                  { label: '合计', value: String(m.total_tokens) },
                ]
                if (typeof m.token_scale === 'number' && m.token_scale !== 1) {
                  tokenRows.push({ label: '校准系数', value: `${m.token_scale}x` })
                }
                const resolvedModel = m.model || modelName || DEFAULT_MODEL_NAME
                const hasWarnDot = diag.divergenceCount > 0 || usagePct >= 70
                const warnDotClass = usagePct >= 85 ? 'bg-rose-500' : 'bg-amber-500'

                return (
                  <>
                    {/* 宽容器：平铺完整指标徽章，统一右对齐 Tooltip 防裁切，模型名限宽截断 */}
                    <div className="hidden @xl:flex items-center justify-end gap-1.5 flex-wrap min-w-0 font-mono text-[10px] text-slate-400 tabular-nums">
                      <InfoTooltip title="耗时拆解" rows={elapsedRows} align="right">
                        <span className="px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400 hover:bg-slate-200/80 dark:hover:bg-slate-700/80 transition-colors">
                          ⏱️ {m.elapsed_seconds}s
                        </span>
                      </InfoTooltip>
                      <InfoTooltip
                        title="Token 消耗"
                        align="right"
                        rows={tokenRows}
                        note="本轮模型计费与上下文计量依据"
                      >
                        <span className="px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400 hover:bg-slate-200/80 dark:hover:bg-slate-700/80 transition-colors">
                          🔢 {m.total_tokens} tokens
                        </span>
                      </InfoTooltip>
                      {diag.showCacheBadge && (
                        <InfoTooltip
                          title="Prompt Cache 缓存命中"
                          align="right"
                          rows={[
                            { label: '命中率', value: `${diag.hitPct}%` },
                            ...(diag.savedPct > 0 ? [{ label: '预估节省', value: `约 ${diag.savedPct}%` }] : []),
                          ]}
                          note={diag.cacheTooltip}
                        >
                          <span className="px-1.5 py-0.5 rounded bg-emerald-50 dark:bg-emerald-950/60 text-emerald-600 dark:text-emerald-400 hover:bg-emerald-100/80 dark:hover:bg-emerald-900/60 transition-colors">
                            ⚡ 缓存 {diag.hitPct}%{diag.savedPct > 0 ? ` · 省约 ${diag.savedPct}%` : ''}
                          </span>
                        </InfoTooltip>
                      )}
                      {diag.divergenceCount > 0 && (
                        <InfoTooltip
                          title="前缀缓存漂移"
                          align="right"
                          rows={[{ label: '漂移次数', value: `${diag.divergenceCount} 次` }]}
                          note={diag.divergenceTooltip}
                        >
                          <span className="px-1.5 py-0.5 rounded bg-amber-50 dark:bg-amber-950/60 text-amber-700 dark:text-amber-300 hover:bg-amber-100/80 dark:hover:bg-amber-900/60 transition-colors">
                            ⚠ 漂移 {diag.divergenceCount}次
                          </span>
                        </InfoTooltip>
                      )}
                      {usage && (
                        <InfoTooltip
                          title="上下文窗口占用"
                          align="right"
                          rows={[
                            { label: '当前已用', value: `${usage.prompt_tokens} tokens` },
                            { label: '窗口上限', value: `${usage.context_window} tokens` },
                            { label: '占比', value: `${usagePct}%` },
                          ]}
                          note="达到 70% 时会自动触发后台压缩，避免超限截断"
                        >
                          <span className={`px-1.5 py-0.5 rounded transition-colors ${usageTone}`}>
                            🧠 {usagePct}%
                          </span>
                        </InfoTooltip>
                      )}
                      {m.code_executions > 0 && (
                        <InfoTooltip
                          title="隔离沙箱执行"
                          align="right"
                          rows={[{ label: '执行次数', value: `${m.code_executions} 次` }]}
                          note="本轮在无网隔离容器中运行 Python / Shell / 脚本的次数"
                        >
                          <span className="px-1.5 py-0.5 rounded bg-blue-50 dark:bg-blue-950/60 text-blue-600 dark:text-blue-400 hover:bg-blue-100/80 dark:hover:bg-blue-900/60 transition-colors">
                            💻 {m.code_executions}次执行
                          </span>
                        </InfoTooltip>
                      )}
                      <InfoTooltip
                        title="本轮调用模型"
                        align="right"
                        rows={[{ label: '模型 ID', value: resolvedModel }]}
                      >
                        <span className="inline-block max-w-[160px] truncate align-bottom text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 transition-colors">
                          {m.model || modelName}
                        </span>
                      </InfoTooltip>
                    </div>

                    {/* 窄容器 / 移动端：收成单个可点击指标摘要胶囊，触屏可点开查看详情 */}
                    <div className="relative @xl:hidden shrink-0">
                      <button
                        type="button"
                        aria-label="查看本轮指标详情"
                        aria-expanded={isMetricsMenuOpen}
                        onClick={(e) => {
                          e.stopPropagation()
                          onToggleMetricsMenu?.(isMetricsMenuOpen ? null : msg.id)
                        }}
                        className={`inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 font-mono text-[10px] tabular-nums transition-colors cursor-pointer ${
                          isMetricsMenuOpen
                            ? 'bg-slate-200/80 text-slate-700 dark:bg-slate-700 dark:text-slate-100'
                            : 'bg-slate-100 text-slate-500 hover:bg-slate-200/80 hover:text-slate-700 dark:bg-slate-800 dark:text-slate-400 dark:hover:bg-slate-700 dark:hover:text-slate-200'
                        }`}
                        title="点击查看本轮指标详情"
                      >
                        <span>⏱️ {m.elapsed_seconds}s</span>
                        <span className="opacity-50">·</span>
                        <span>{formatCompactTokens(m.total_tokens)}</span>
                        {hasWarnDot && (
                          <span className={`h-1.5 w-1.5 rounded-full ${warnDotClass} shrink-0`} aria-hidden="true" />
                        )}
                      </button>

                      {isMetricsMenuOpen && (
                        <div
                          role="dialog"
                          aria-label="本轮运行指标"
                          onClick={(e) => e.stopPropagation()}
                          className="absolute bottom-full right-0 z-30 mb-1.5 w-64 max-w-[calc(100vw-32px)] rounded-xl border border-slate-200 bg-white p-2.5 shadow-xl text-[11px] text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 space-y-2"
                        >
                          <div className="space-y-0.5">
                            <div className="font-semibold text-slate-800 dark:text-slate-100">耗时拆解</div>
                            {elapsedRows.map((row) => (
                              <div key={row.label} className="flex items-center justify-between gap-2 text-[10px]">
                                <span className="text-slate-500 dark:text-slate-400">{row.label}</span>
                                <span className="font-mono tabular-nums">{row.value}</span>
                              </div>
                            ))}
                          </div>
                          <div className="border-t border-slate-100 pt-1.5 dark:border-slate-800 space-y-0.5">
                            <div className="font-semibold text-slate-800 dark:text-slate-100">Token 消耗</div>
                            {tokenRows.map((row) => (
                              <div key={row.label} className="flex items-center justify-between gap-2 text-[10px]">
                                <span className="text-slate-500 dark:text-slate-400">{row.label}</span>
                                <span className="font-mono tabular-nums">{row.value}</span>
                              </div>
                            ))}
                          </div>
                          {(diag.showCacheBadge || diag.divergenceCount > 0) && (
                            <div className="border-t border-slate-100 pt-1.5 dark:border-slate-800 space-y-0.5">
                              <div className="font-semibold text-slate-800 dark:text-slate-100">缓存与漂移</div>
                              {diag.showCacheBadge && (
                                <div className="flex items-center justify-between gap-2 text-[10px]">
                                  <span className="text-slate-500 dark:text-slate-400">缓存命中</span>
                                  <span className="font-mono tabular-nums text-emerald-600 dark:text-emerald-400">
                                    {diag.hitPct}%{diag.savedPct > 0 ? ` · 省约 ${diag.savedPct}%` : ''}
                                  </span>
                                </div>
                              )}
                              {diag.divergenceCount > 0 && (
                                <div className="flex items-center justify-between gap-2 text-[10px]">
                                  <span className="text-slate-500 dark:text-slate-400">前缀漂移</span>
                                  <span className="font-mono tabular-nums text-amber-600 dark:text-amber-400">
                                    {diag.divergenceCount} 次
                                  </span>
                                </div>
                              )}
                            </div>
                          )}
                          {(usage || m.code_executions > 0) && (
                            <div className="border-t border-slate-100 pt-1.5 dark:border-slate-800 space-y-0.5">
                              {usage && (
                                <div className="flex items-center justify-between gap-2 text-[10px]">
                                  <span className="text-slate-500 dark:text-slate-400">上下文占用</span>
                                  <span className="font-mono tabular-nums">
                                    {usage.prompt_tokens}/{usage.context_window} ({usagePct}%)
                                  </span>
                                </div>
                              )}
                              {m.code_executions > 0 && (
                                <div className="flex items-center justify-between gap-2 text-[10px]">
                                  <span className="text-slate-500 dark:text-slate-400">沙箱执行</span>
                                  <span className="font-mono tabular-nums">{m.code_executions} 次</span>
                                </div>
                              )}
                            </div>
                          )}
                          <div className="border-t border-slate-100 pt-1.5 dark:border-slate-800 flex items-start justify-between gap-2 text-[10px]">
                            <span className="text-slate-500 dark:text-slate-400 shrink-0">模型</span>
                            <span className="font-mono break-all text-right text-slate-600 dark:text-slate-300">
                              {resolvedModel}
                            </span>
                          </div>
                        </div>
                      )}
                    </div>
                  </>
                )
              })() : (
                <div className="font-mono text-[10px] text-slate-400 flex items-center justify-end gap-1 min-w-0 max-w-[140px] @xl:max-w-[220px]">
                  <span className="truncate">{modelName || DEFAULT_MODEL_NAME}</span>
                  {msg.elapsedSeconds ? <span className="shrink-0 tabular-nums">· {msg.elapsedSeconds}s</span> : null}
                </div>
              )}
            </div>
            )
          })()}
        </div>
      )}
    </div>
  )
})

const EMPTY_FOLLOWUP_REPLIES: ChatMessage[] = []

export function AgentChatMessages({
  messages, bots, activeBotId, activeRun, modelName, containerWidthClass = 'max-w-4xl', lastAssistantMessageId,
  isBotBusy, isStopping, isClearingHistory, isResolvingApproval, submittingQuestionId, submittingSecureFormId = null,
  copiedCodeId, copyToClipboard, canDistillSkill = false, distillingMessageId = null, onDistillSkill,
  distillingExperienceMessageId = null, onDistillExperience, capturingEvalMessageId = null, onCaptureEvalCase,
  getAttachmentIcon, setPreviewImage, onPreviewArtifact, onOpenCitationDoc, onOpenLiveDesktop, activeLiveSessionId,
  onEditAndResend, onOpenRewindTimeline, onInlineEditStateChange,
  handleRegenerate, onRewindToMessage, onDeleteTurn, rewindingMessageId = null, resumableCheckpoint = null, onResumeCheckpoint, onForkFromMessage, forkingMessageId = null, handleExportAllFiles, onOpenExtensions, onSelectBot, handleApprovalDecision,
  handleQuestionResponse, handleSecureFormSubmit, handleSendMessage,
}: AgentChatMessagesProps) {
  const [openActionMsgId, setOpenActionMsgId] = useState<string | null>(null)
  const [openMetricsMsgId, setOpenMetricsMsgId] = useState<string | null>(null)
  const [editingMsgId, setEditingMsgId] = useState<string | null>(null)
  const [editingDraft, setEditingDraft] = useState<string>('')
  const [editingModeBusy, setEditingModeBusy] = useState<'rewind' | 'fork' | null>(null)
  const [confirmAction, setConfirmAction] = useState<{ msgId: string; kind: 'rewind' | 'delete' } | null>(null)

  useEffect(() => {
    setOpenActionMsgId(null)
    setOpenMetricsMsgId(null)
    setEditingMsgId(null)
    setEditingDraft('')
    setEditingModeBusy(null)
    setConfirmAction(null)
  }, [activeBotId])

  useEffect(() => {
    onInlineEditStateChange?.(Boolean(editingMsgId))
    return () => {
      if (editingMsgId) onInlineEditStateChange?.(false)
    }
  }, [editingMsgId, onInlineEditStateChange])

  useEffect(() => {
    if (!openActionMsgId && !openMetricsMsgId && !confirmAction) return
    const onDocClick = () => {
      setOpenActionMsgId(null)
      setOpenMetricsMsgId(null)
      setConfirmAction(null)
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        if (confirmAction) {
          e.stopPropagation()
        }
        setOpenActionMsgId(null)
        setOpenMetricsMsgId(null)
        setConfirmAction(null)
      }
    }
    document.addEventListener('click', onDocClick)
    window.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('click', onDocClick)
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [openActionMsgId, openMetricsMsgId, confirmAction])

  const turnMetaByMsgId = useMemo(() => {
    const map = new Map<string, { removedCount: number; removedTurnCount: number; turnMessageCount: number }>()
    for (const entry of buildRewindTimeline(messages)) {
      map.set(entry.messageId, {
        removedCount: entry.removedCount,
        removedTurnCount: entry.removedTurnCount,
        turnMessageCount: entry.turnMessageCount,
      })
    }
    return map
  }, [messages])

  const handleStartEdit = useCallback((message: ChatMessage) => {
    setConfirmAction(null)
    setEditingMsgId(message.id)
    setEditingDraft(message.content || '')
    setEditingModeBusy(null)
  }, [])

  const handleCancelEdit = useCallback(() => {
    setEditingMsgId(null)
    setEditingDraft('')
    setEditingModeBusy(null)
  }, [])

  const handleToggleConfirmAction = useCallback((msgId: string, kind: 'rewind' | 'delete' | null) => {
    setOpenActionMsgId(null)
    setOpenMetricsMsgId(null)
    setConfirmAction(kind ? { msgId, kind } : null)
  }, [])

  const handleSubmitEdit = useCallback(async (message: ChatMessage, mode: 'rewind' | 'fork') => {
    if (!onEditAndResend) return
    const nextContent = editingDraft.trim()
    if (!nextContent && !(message.attachments && message.attachments.length > 0)) return
    setEditingModeBusy(mode)
    try {
      const ok = await onEditAndResend(message, nextContent, mode)
      if (ok) {
        setEditingMsgId(null)
        setEditingDraft('')
      }
    } finally {
      setEditingModeBusy(null)
    }
  }, [editingDraft, onEditAndResend])

  const followupsByMessageId = useMemo(() => {
    const index = new Map<string, ChatMessage[]>()
    for (const message of messages) {
      if (message.role !== 'user') continue
      const followup = (message.metadata as Record<string, unknown> | undefined)?.question_followup as
        | { message_id?: unknown }
        | undefined
      if (followup && typeof followup.message_id === 'string' && followup.message_id) {
        const list = index.get(followup.message_id)
        if (list) {
          list.push(message)
        } else {
          index.set(followup.message_id, [message])
        }
      }
    }
    return index
  }, [messages])

  return (
    <>
      {messages.map((msg) => {
        const targetId = msg.metadata?.persisted_message_id || msg.id
        const turnMeta = msg.role === 'user' ? turnMetaByMsgId.get(msg.id) : undefined
        const isRowEditing = editingMsgId === msg.id
        return (
          <AgentMessageRow
            key={msg.id}
            msg={msg}
            bots={bots}
            activeBotId={activeBotId}
            activeRun={msg.isStreaming ? activeRun : undefined}
            modelName={modelName}
            containerWidthClass={containerWidthClass}
            isLastAssistantMessage={msg.id === lastAssistantMessageId}
            isBotBusy={isBotBusy}
            isStopping={isStopping}
            isClearingHistory={isClearingHistory}
            isResolvingApproval={isResolvingApproval}
            submittingQuestionId={submittingQuestionId}
            submittingSecureFormId={submittingSecureFormId}
            copiedCodeId={copiedCodeId}
            followupReplies={followupsByMessageId.get(targetId) ?? EMPTY_FOLLOWUP_REPLIES}
            copyToClipboard={copyToClipboard}
            canDistillSkill={canDistillSkill}
            distillingMessageId={distillingMessageId}
            onDistillSkill={onDistillSkill}
            distillingExperienceMessageId={distillingExperienceMessageId}
            onDistillExperience={onDistillExperience}
            capturingEvalMessageId={capturingEvalMessageId}
            onCaptureEvalCase={onCaptureEvalCase}
            getAttachmentIcon={getAttachmentIcon}
            setPreviewImage={setPreviewImage}
            onPreviewArtifact={onPreviewArtifact}
            onOpenCitationDoc={onOpenCitationDoc}
            onOpenLiveDesktop={onOpenLiveDesktop}
            activeLiveSessionId={activeLiveSessionId}
            onEditAndResend={onEditAndResend}
            onOpenRewindTimeline={onOpenRewindTimeline}
            isEditing={isRowEditing}
            editDraft={isRowEditing ? editingDraft : ''}
            editingModeBusy={isRowEditing ? editingModeBusy : null}
            onStartEdit={handleStartEdit}
            onEditDraftChange={setEditingDraft}
            onCancelEdit={handleCancelEdit}
            onSubmitEdit={handleSubmitEdit}
            confirmActionKind={confirmAction?.msgId === msg.id ? confirmAction.kind : null}
            onToggleConfirmAction={handleToggleConfirmAction}
            removedCount={turnMeta?.removedCount}
            removedTurnCount={turnMeta?.removedTurnCount}
            turnMessageCount={turnMeta?.turnMessageCount}
            handleRegenerate={handleRegenerate}
            onRewindToMessage={onRewindToMessage}
            onDeleteTurn={onDeleteTurn}
            rewindingMessageId={rewindingMessageId}
            resumableCheckpoint={resumableCheckpoint}
            onResumeCheckpoint={onResumeCheckpoint}
            onForkFromMessage={onForkFromMessage}
            forkingMessageId={forkingMessageId}
            handleExportAllFiles={handleExportAllFiles}
            onOpenExtensions={onOpenExtensions}
            onSelectBot={onSelectBot}
            handleApprovalDecision={handleApprovalDecision}
            handleQuestionResponse={handleQuestionResponse}
            handleSecureFormSubmit={handleSecureFormSubmit}
            handleSendMessage={handleSendMessage}
            isActionMenuOpen={openActionMsgId === msg.id}
            onToggleActionMenu={(id) => {
              setOpenMetricsMsgId(null)
              setOpenActionMsgId(id)
            }}
            isMetricsMenuOpen={openMetricsMsgId === msg.id}
            onToggleMetricsMenu={(id) => {
              setOpenActionMsgId(null)
              setOpenMetricsMsgId(id)
            }}
          />
        )
      })}
    </>
  )
}
