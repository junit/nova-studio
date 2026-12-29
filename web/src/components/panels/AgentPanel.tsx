import React, { useState, useEffect, useLayoutEffect, useRef, useMemo, useCallback } from 'react'
import { MODELS_UPDATED_EVENT, type AvailableChatModel } from '@/lib/model-registry'
import type { SessionReadOnlyLockState } from '@/lib/tenant-governance'
import {
  Bot,
  Sparkles,
  Send,
  Square,
  Plus,
  Trash2,
  Edit3,
  Brain,
  Zap,
  Settings,
  AtSign,
  RefreshCw,
  Copy,
  Check,
  Shield,
  ShieldCheck,
  Search,
  ExternalLink,
  History,
  Key,
  Server,
  ArrowRight,
  FileText,
  Lock,
  ArrowDown,
  CheckCircle2,
  Clock,
  Loader2,
  Paperclip,
  FileSpreadsheet,
  Image as ImageIcon,
  X,
  Download,
  Share2,
  Globe,
  Menu,
  Blocks,
  MessageCircleQuestion,
  MessageSquare,
  MessageSquarePlus,
  MoreHorizontal,
  ChevronDown,
  Cpu,
  Layers,
  Maximize2,
  Minimize2,
  Plug,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import {
  DEFAULT_BASE_URL,
  DEFAULT_MODEL_NAME,
  DEFAULT_PROVIDER_ID,
  getServiceBadgeClasses,
  getServiceMeta,
} from '@/lib/defaults'
import { DEFAULT_CLOUD_SERVICES, useApiStore } from '@/stores/apiStore'
import { getServiceProtocolMeta } from '@/lib/protocol-ui-adapters'
import { MarkdownView } from '@/components/common/MarkdownView'
import { CodeEditor } from '@/components/common/CodeEditor'
import { AuthenticatedImage } from '@/components/common/AuthenticatedImage'
import { downloadWithAuth, getAccessToken, openWithAuth } from '@/lib/auth'
import { SlashCommandMenu, SlashCommandSelection } from './agent/SlashCommandMenu'
import { AgentChatHeader } from './agent/AgentChatHeader'
import { AgentChatComposer } from './agent/AgentChatComposer'
import { EvolutionProposalBanner } from './agent/EvolutionProposalBanner'
import { ProactiveSuggestionsBanner } from './agent/ProactiveSuggestionsBanner'
import { AgentChatMessages } from './agent/AgentChatMessages'
import { AgentBotDialogs } from './agent/AgentBotDialogs'
import { AgentPanelModals } from './agent/AgentPanelModals'
import { ExperienceDistillDialog, type ExperienceDistillResult } from './agent/ExperienceDistillDialog'
import { ArtifactPreviewDrawer, type PreviewableArtifactFile } from './agent/ArtifactPreviewDrawer'
import { KbDocDetailDrawer } from './knowledge/KbDocDetailDrawer'
import { BrowserLiveDrawer } from './agent/BrowserLiveDrawer'
import { SandboxTerminalDrawer } from './agent/SandboxTerminalDrawer'
import { useAgentLiveBrowser } from './agent/useAgentLiveBrowser'
import {
  resolveFrontendBrowserBackend,
  resolveNextBrowserViewMode,
  type BrowserBackendPreference,
} from '@/lib/browser-live-layout'
import { ChatQuestionOutline } from './agent/ChatQuestionOutline'
import { ConsentGateCard, type ApprovalData } from './agent/ConsentGateCard'
import { AgentSecureFormCard } from './agent/AgentSecureFormCard'
import type { ScriptSkillDraft, SkillSecurityScanReport } from './agent/SkillSecurityReportView'
import { AgentAssetDrawer, type AgentAssetTab } from './agent/AgentAssetDrawer'
import { findPendingQuestion } from '@/lib/agent-questions'
import { receiveSecureForm, type AgentSecureFormData } from '@/lib/agent-secure-forms'
import {
  DEFAULT_SESSION_KB_OVERRIDE,
  buildChatKnowledgePayload,
  clearAllSessionKnowledge,
  hasSessionKnowledgeOverride,
  resolveEffectiveSharedKbs,
  toggleSessionSharedKb,
  type SessionKnowledgeOverride,
  type SessionSharedKbItem,
} from '@/lib/session-knowledge'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { dialogStyles } from '@/components/common/dialogStyles'
import { LazyBoundary, lazyComponent } from '@/components/common/LazyBoundary'
import { copyText } from '@/lib/clipboard'
import { extractApiError } from '@/lib/http'
import { readAppStorage, writeAppStorage } from '@/lib/storage'
import { bumpEntryFence, createThreadLedger, recordLiveWrite, recordTombstone } from '@/lib/threadLedger'
import { McpInputInbox } from './agent/McpInputInbox'
import type { ScriptSkillItem } from './agent/drawer/types'
import type {
  ActiveRunSummary,
  AttachmentData,
  ChatMessage,
  CitationItem,
  EvolutionProposalItem,
  MemoryConsolidationHistoryItem,
  MemoryConsolidationReport,
  PatrolConfig,
  ProactiveSuggestionItem,
  ResumableCheckpoint,
} from './agent/types'
import { useAgentAttachments } from './agent/useAgentAttachments'
import { useAgentFiles } from './agent/useAgentFiles'
import { useAgentKnowledge } from './agent/useAgentKnowledge'
import { useAgentRun } from './agent/useAgentRun'
import { useAgentInteractions } from './agent/useAgentInteractions'
import { useAgentChat } from './agent/useAgentChat'
import { useAgentHistoryScroll } from './agent/useAgentHistoryScroll'
import { useAgentCommandCatalog } from './agent/useAgentCommandCatalog'
import { useAgentComposer, type MentionExtensionItem } from './agent/useAgentComposer'
import {
  buildBotFilterOptions,
  classifyBotCategory,
  countRunningBots,
  filterAndSortBots,
  partitionBotSections,
} from './agent/botListUtils'
import {
  BotSummary,
  LLMConfigData,
  MemoryTombstoneItem,
} from './agent/drawer/types'


import { AgentEditProfileDialog, type EditProfileFormData } from './agent/AgentEditProfileDialog'

const AVATAR_PRESETS = ['🤖', '⚡', '🛡️', '🔍', '📊', '🚀', '💬', '👑', '🛠️', '🎯', '💡', '🐧', '🐱', '🦊', '🌐']

const ExtensionManagerDialog = lazyComponent(() =>
  import('./agent/ExtensionManagerDialog').then(({ ExtensionManagerDialog }) => ({ default: ExtensionManagerDialog }))
)
const ScriptSkillEditor = lazyComponent(() =>
  import('./agent/ScriptSkillEditor').then(({ ScriptSkillEditor }) => ({ default: ScriptSkillEditor }))
)
const ScriptSkillReview = lazyComponent(() =>
  import('./agent/SkillReviewPanel').then(({ ScriptSkillReview }) => ({ default: ScriptSkillReview }))
)

function formatChatTime(timestamp?: string): string {
  if (!timestamp) return ''
  try {
    const date = new Date(timestamp)
    if (isNaN(date.getTime())) return ''
    const now = new Date()
    const isToday =
      date.getDate() === now.getDate() &&
      date.getMonth() === now.getMonth() &&
      date.getFullYear() === now.getFullYear()
    if (isToday) {
      return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false })
    }
    const yesterday = new Date(now)
    yesterday.setDate(yesterday.getDate() - 1)
    const isYesterday =
      date.getDate() === yesterday.getDate() &&
      date.getMonth() === yesterday.getMonth() &&
      date.getFullYear() === yesterday.getFullYear()
    if (isYesterday) {
      return '昨天'
    }
    const isThisYear = date.getFullYear() === now.getFullYear()
    if (isThisYear) {
      return `${date.getMonth() + 1}/${date.getDate()}`
    }
    return `${date.getFullYear()}/${date.getMonth() + 1}/${date.getDate()}`
  } catch {
    return ''
  }
}

function getAttachmentIcon(category?: string, type?: string) {
  if (category === 'table' || type === 'xlsx' || type === 'csv' || type === 'xls') {
    return <FileSpreadsheet className="h-4 w-4 text-emerald-500" />
  }
  if (category === 'image') {
    return <ImageIcon className="h-4 w-4 text-purple-500" />
  }
  return <FileText className="h-4 w-4 text-blue-500" />
}

const BOT_AVATAR_PRESETS = [
  '🤖', '🛡️', '⚡', '🔍', '📊', '🛠️', '🎯', '💡',
  '🚀', '👑', '🧙', '🧭', '💬', '🎧', '🦾', '🧪',
]

const inferAvatarFromText = (text: string): string => {
  const t = text.toLowerCase()
  if (/风控|安全|拦截|黑名单|防护|违规|审核|security|risk/.test(t)) return '🛡️'
  if (/巡检|排查|监控|检测|诊断|健康|inspector|monitor/.test(t)) return '🔍'
  if (/群|社群|讨论组|成员|group/.test(t)) return '👥'
  if (/消息|聊天|对话|通知|推送|广播|撤回|msg|chat/.test(t)) return '💬'
  if (/数据|分析|统计|报表|对账|活跃|data|stats|metrics/.test(t)) return '📊'
  if (/运维|压测|性能|系统|高可用|ops|perf/.test(t)) return '⚡'
  if (/测试|验证|自动化|回归|test|qa/.test(t)) return '🧪'
  if (/客服|答疑|服务|接待|service|support/.test(t)) return '🎧'
  if (/文档|知识|帮助|规范|doc|wiki/.test(t)) return '📚'
  return '🤖'
}

export interface AgentPanelProps {
  onNavigateToSettings?: () => void
  onNavigateToExtensions?: (opts?: { tab?: 'mcp' | 'skill_package'; assetId?: string }) => void
}

export const AgentPanel: React.FC<AgentPanelProps> = (props) => {
  const { onNavigateToSettings, onNavigateToExtensions } = props ?? {}
  const showToast = useApiStore((state) => state.showToast)
  const apis = useApiStore((state) => state.apis)
  const activeServiceId = useApiStore((state) => state.activeServiceId)
  const cloudServices = useApiStore((state) => state.cloudServices)
  const setSettingsTarget = useApiStore((state) => state.setSettingsTarget)
  const openModelSettings = useCallback(() => {
    setSettingsTarget({ section: 'model' })
    onNavigateToSettings?.()
  }, [setSettingsTarget, onNavigateToSettings])
  const openSandboxSettings = useCallback(() => {
    setSettingsTarget({ section: 'sandbox' })
    onNavigateToSettings?.()
  }, [setSettingsTarget, onNavigateToSettings])
  const openServiceSettings = useCallback(() => {
    setSettingsTarget({ section: 'services' })
    onNavigateToSettings?.()
  }, [setSettingsTarget, onNavigateToSettings])
  const [quickstartDismissed, setQuickstartDismissed] = useState<boolean>(() => {
    try {
      return typeof localStorage !== 'undefined' && localStorage.getItem('nova_quickstart_dismissed') === '1'
    } catch {
      return false
    }
  })
  const openSecuritySettings = useCallback(() => {
    setSettingsTarget({ section: 'security' })
    onNavigateToSettings?.()
  }, [setSettingsTarget, onNavigateToSettings])
  const availableServices = cloudServices.length > 0 ? cloudServices : DEFAULT_CLOUD_SERVICES
  const totalApisCount =
    availableServices.reduce((sum, s) => sum + (s.api_count || 0), 0) || apis.length

  // 智能体列表与当前选中
  const [bots, setBots] = useState<BotSummary[]>([])
  const [isLoadingBots, setIsLoadingBots] = useState<boolean>(true)
  const [activeBotId, setActiveBotId] = useState<string>('')
  const [activeBot, setActiveBot] = useState<any>(null)
  const isLightweightMode = (activeBot?.service_scope || 'all').toLowerCase() === 'none'
  const isDelegationEnabled = !isLightweightMode && activeBot?.runtime_profile?.delegation_enabled !== false

  // 智能体动态分类筛选、运行态过滤与搜索
  const [botFilter, setBotFilter] = useState<string>('all')
  const [onlyRunningBots, setOnlyRunningBots] = useState<boolean>(false)
  const [botSearchQuery, setBotSearchQuery] = useState<string>('')

  // 会话状态
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [durableApprovals, setDurableApprovals] = useState<ApprovalData[]>([])
  const [pendingSecureForms, setPendingSecureForms] = useState<AgentSecureFormData[]>([])
  const [approvalHistory, setApprovalHistory] = useState<ApprovalData[]>([])
  const [showApprovalHistory, setShowApprovalHistory] = useState(false)
  const [loadingApprovalHistory, setLoadingApprovalHistory] = useState(false)
  const approvalHistoryAbortRef = useRef<AbortController | null>(null)
  const [hasMoreHistory, setHasMoreHistory] = useState<boolean>(false)
  const [totalHistoryCount, setTotalHistoryCount] = useState<number>(0)
  const [isLoadingHistory, setIsLoadingHistory] = useState<boolean>(false)
  const isChatHydrating = isLoadingBots || isLoadingHistory
  const [historyLoadError, setHistoryLoadError] = useState<string | null>(null)
  const [inputMessage, setInputMessage] = useState<string>('')
  const [isGenerating, setIsGenerating] = useState<boolean>(false)
  const [isStopping, setIsStopping] = useState(false)
  const [isClearingHistory, setIsClearingHistory] = useState(false)
  const [isStartingNewTopic, setIsStartingNewTopic] = useState(false)
  const historyDeleteControllerRef = useRef<AbortController | null>(null)
  const pendingQuestion = useMemo(() => {
    for (let index = messages.length - 1; index >= 0; index--) {
      const question = findPendingQuestion(messages[index].questionCards)
      if (question) return question
    }
    return undefined
  }, [messages])
  const lastAssistantMessageId = useMemo(
    () => [...messages].reverse().find((msg) => msg.role === 'assistant')?.id,
    [messages],
  )
  const abortControllerRef = useRef<AbortController | null>(null)
  const botSwitchAbortRef = useRef<AbortController | null>(null)
  const activeRunsInFlightRef = useRef<AbortController | null>(null)
  const isHistoryLoadingRef = useRef<boolean>(false)
  const activeBotIdRef = useRef(activeBotId)
  const botRequestEpochRef = useRef(0)
  const panelLifetimeRef = useRef({ mounted: true, token: getAccessToken() })
  const questionSubmissionRef = useRef<AbortController | null>(null)
  const approvalSubmissionRef = useRef<AbortController | null>(null)
  const historyRequestSequenceRef = useRef(0)
  const historyRetryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const streamRecoveryRef = useRef({ timer: null as ReturnType<typeof setTimeout> | null, attempts: 0, inFlight: false, retryRequested: false })
  const isCurrentPanel = () => panelLifetimeRef.current.mounted && panelLifetimeRef.current.token === getAccessToken()
  const isCurrentBotRequest = (botId: string, epoch: number) =>
    isCurrentPanel() && activeBotIdRef.current === botId && botRequestEpochRef.current === epoch
  const cancelStreamRecovery = () => {
    if (streamRecoveryRef.current.timer !== null) clearTimeout(streamRecoveryRef.current.timer)
    streamRecoveryRef.current = { timer: null, attempts: 0, inFlight: false, retryRequested: false }
  }
  const invalidateHistoryRequests = (resetRecovery = true) => {
    if (resetRecovery) cancelStreamRecovery()
    historyRequestSequenceRef.current++
    if (historyRetryTimerRef.current !== null) clearTimeout(historyRetryTimerRef.current)
    historyRetryTimerRef.current = null
    cancelEarlierHistory()
  }
  const scheduleStreamRecovery = (botId: string, epoch: number) => {
    if (!isCurrentBotRequest(botId, epoch) || historyDeleteControllerRef.current || isHistoryLoadingRef.current) return
    const recovery = streamRecoveryRef.current
    if (recovery.inFlight) { recovery.retryRequested = true; return }
    if (recovery.timer !== null) return
    const delay = Math.min(15000, 1000 * 2 ** Math.min(recovery.attempts++, 4))
    recovery.timer = setTimeout(async () => {
      recovery.timer = null
      if (!isCurrentBotRequest(botId, epoch) || abortControllerRef.current
        || historyDeleteControllerRef.current || isHistoryLoadingRef.current) return
      recovery.inFlight = true
      recovery.retryRequested = false
      try {
        await loadBotHistory(botId, epoch, true)
      } finally {
        recovery.inFlight = false
        if (streamRecoveryRef.current === recovery && recovery.retryRequested) scheduleStreamRecovery(botId, epoch)
      }
    }, delay)
  }
  const messagesEndRef = useRef<HTMLDivElement>(null)

  const {
    attachedFiles,
    attachedFilesRef,
    setAttachedFiles,
    isUploadingFile,
    isDraggingOver,
    fileInputRef,
    uploadFiles,
    handleFileInputChange,
    handlePaste,
    handleDragOver,
    handleDragLeave,
    handleDrop,
    revokeLocalPreviewUrl,
    revokeDetachedPreviewUrls,
    resetAttachments,
  } = useAgentAttachments({
    activeBotId,
    requestEpochRef: botRequestEpochRef,
    isCurrentBotRequest,
    showToast,
  })

  // 全局所有智能体的后台运行状态（映射 bot_id -> ActiveRunSummary）
  const [activeRunsMap, setActiveRunsMap] = useState<Record<string, ActiveRunSummary>>({})
  const activeRunPollSequenceRef = useRef(0)
  const activeRunRevisionsRef = useRef<Record<string, number>>({})
  const lastTerminalRunRef = useRef<Record<string, string>>({})
  const threadLedgerRef = useRef(createThreadLedger())
  const markActiveRunChange = (botId: string) => {
    activeRunRevisionsRef.current[botId] = (activeRunRevisionsRef.current[botId] || 0) + 1
  }
  const isBotBusy = isGenerating || isStopping || activeRunsMap[activeBotId]?.status === 'running'

  const runningBotsCount = useMemo(
    () => countRunningBots(bots, activeRunsMap),
    [bots, activeRunsMap],
  )

  useEffect(() => {
    if (runningBotsCount === 0 && onlyRunningBots) {
      setOnlyRunningBots(false)
    }
  }, [runningBotsCount, onlyRunningBots])

  const botFilterOptions = useMemo(
    () => buildBotFilterOptions(bots, availableServices),
    [bots, availableServices],
  )

  useEffect(() => {
    if (botFilter !== 'all' && !botFilterOptions.some((opt) => opt.key === botFilter)) {
      setBotFilter('all')
    }
  }, [botFilter, botFilterOptions])

  const filteredBots = useMemo(
    () => filterAndSortBots(bots, activeRunsMap, availableServices, {
      filterKey: botFilter,
      searchQuery: botSearchQuery,
      onlyRunning: onlyRunningBots,
    }),
    [bots, activeRunsMap, availableServices, botFilter, botSearchQuery, onlyRunningBots],
  )

  const botSections = useMemo(
    () => partitionBotSections(filteredBots, activeRunsMap, {
      groupWhenLarge: botFilter === 'all' && !onlyRunningBots && !botSearchQuery.trim(),
    }),
    [filteredBots, activeRunsMap, botFilter, onlyRunningBots, botSearchQuery],
  )

  useLayoutEffect(() => {
    panelLifetimeRef.current.mounted = true
    return () => {
      panelLifetimeRef.current.mounted = false
      botRequestEpochRef.current++
      activeRunPollSequenceRef.current++
      invalidateHistoryRequests()
      invalidateInteractionRequests()
      abortControllerRef.current?.abort()
      abortControllerRef.current = null
      botSwitchAbortRef.current?.abort()
      botSwitchAbortRef.current = null
      activeRunsInFlightRef.current?.abort()
      activeRunsInFlightRef.current = null
      isHistoryLoadingRef.current = false
      historyDeleteControllerRef.current?.abort()
      historyDeleteControllerRef.current = null
    }
  }, [])

  // 查询全局正在运行的智能体任务列表（同时防止慢网下并发轮询打满连接池）
  const fetchActiveRuns = useCallback(async () => {
    if (!isCurrentPanel() || activeRunsInFlightRef.current) return
    const sequence = ++activeRunPollSequenceRef.current
    const revisions = { ...activeRunRevisionsRef.current }
    const token = getAccessToken()
    const pollController = new AbortController()
    activeRunsInFlightRef.current = pollController
    try {
      const res = await fetch('/api/agent/active-runs', { signal: pollController.signal })
      if (res.ok) {
        const data = await res.json()
        if (isCurrentPanel() && data.active_runs && sequence === activeRunPollSequenceRef.current && token === getAccessToken()) {
          setActiveRunsMap(previous => {
            if (!isCurrentPanel() || sequence !== activeRunPollSequenceRef.current || token !== getAccessToken()) return previous
            const next: Record<string, ActiveRunSummary> = {}
            for (const botId of new Set([...Object.keys(previous), ...Object.keys(data.active_runs)])) {
              // A poll started before a local/SSE transition cannot overwrite it.
              if ((revisions[botId] || 0) !== (activeRunRevisionsRef.current[botId] || 0)) {
                if (previous[botId]) next[botId] = previous[botId]
                continue
              }
              const run = data.active_runs[botId]
              if (run?.status === 'running' && run.run_id !== lastTerminalRunRef.current[botId]) next[botId] = run
            }
            return next
          })
        }
      }
    } catch (error: any) {
      if (error?.name !== 'AbortError') {
        // 忽略短暂网络闪断
      }
    } finally {
      if (activeRunsInFlightRef.current === pollController) {
        activeRunsInFlightRef.current = null
      }
    }
  }, [])

  const hasActiveRuns = Object.keys(activeRunsMap).length > 0 || isGenerating

  useEffect(() => {
    fetchActiveRuns()
  }, [fetchActiveRuns])

  // 定时与自适应轮询后台运行任务（页面隐藏时暂停，恢复可见时立即刷新）
  useEffect(() => {
    const poll = () => {
      if (typeof document !== 'undefined' && document.hidden) return
      fetchActiveRuns()
    }
    const timer = setInterval(poll, hasActiveRuns ? 1800 : 3500)
    const onVisibilityChange = () => {
      if (typeof document !== 'undefined' && !document.hidden) {
        fetchActiveRuns()
      }
    }
    if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
      document.addEventListener('visibilitychange', onVisibilityChange)
    }
    return () => {
      clearInterval(timer)
      if (typeof document !== 'undefined' && typeof document.removeEventListener === 'function') {
        document.removeEventListener('visibilitychange', onVisibilityChange)
      }
    }
  }, [fetchActiveRuns, hasActiveRuns])

  // Another tab can start a run, and a disconnected reader can miss its end.
  // Re-read the authoritative turn before attaching; the summary alone cannot
  // restore answers, attachments or question outcomes.
  useEffect(() => {
    if (
      activeRunsMap[activeBotId]?.status === 'running'
      && !isGenerating
      && !isStopping
      && !abortControllerRef.current
      && !isHistoryLoadingRef.current
      && !isLoadingHistory
    ) {
      scheduleStreamRecovery(activeBotId, botRequestEpochRef.current)
    }
  }, [activeBotId, activeRunsMap, isGenerating, isStopping, isLoadingHistory])

  const {
    messagesContainerRef,
    messagesContentRef,
    userScrolledUpRef,
    showScrollBottom,
    setShowScrollBottom,
    isLoadingMoreHistory,
    cancelEarlierHistory,
    loadEarlierHistory,
    handleScroll,
    handleWheel,
    scrollToBottom,
    pinToBottomIfFollowing,
  } = useAgentHistoryScroll({
    activeBotId,
    messages,
    isGenerating,
    hasMoreHistory,
    requestEpochRef: botRequestEpochRef,
    historyRequestSequenceRef,
    historyDeleteControllerRef,
    isCurrentPanel,
    isCurrentBotRequest,
    setMessages,
    setHasMoreHistory,
    setTotalHistoryCount,
  })

  const handleForkFromMessage = async (msg: ChatMessage) => {
    const botId = activeBotId
    if (!botId || forkingMessageId || isBotBusy || isClearingHistory) return
    const targetMsgId = msg.metadata?.persisted_message_id || msg.id
    if (!targetMsgId) return
    setForkingMessageId(msg.id)
    try {
      const resp = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/branches/fork`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ from_message_id: targetMsgId, capture_workspace: true }),
      })
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : '分叉会话失败')
      }
      await loadBotHistory(botId, botRequestEpochRef.current)
      const branchName = String(data?.branch?.name || '新分支')
      showToast({
        type: 'success',
        message: `已分叉到新分支「${branchName}」（原分支已完整保留）`,
      })
    } catch (err) {
      showToast({
        type: 'error',
        message: err instanceof Error ? err.message : '分叉会话失败',
      })
    } finally {
      setForkingMessageId(null)
    }
  }

  const handleRewindSession = async ({
    messageId,
    uiMessageId,
    turns = 1,
    restoreWorkspace = false,
    fallbackPrompt,
  }: {
    messageId?: string
    uiMessageId?: string
    turns?: number
    restoreWorkspace?: boolean
    fallbackPrompt?: string
  }): Promise<boolean> => {
    const botId = activeBotId
    if (!botId || rewindingMessageId || isBotBusy || isClearingHistory) return false
    setRewindingMessageId(uiMessageId || messageId || '__slash__')
    try {
      const resp = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/rewind`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ...(messageId ? { message_id: messageId } : { turns }),
          restore_workspace: Boolean(restoreWorkspace),
        }),
      })
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : '回退会话失败')
      }
      bumpEntryFence(threadLedgerRef.current, botId)
      await loadBotHistory(botId, botRequestEpochRef.current)
      void loadBotDetails(botId, botRequestEpochRef.current)
      const restoredPrompt = typeof data.restored_prompt === 'string' && data.restored_prompt
        ? data.restored_prompt
        : (fallbackPrompt || '')
      if (restoredPrompt) {
        setInputMessage(restoredPrompt)
      }
      if (data.restored_command && typeof data.restored_command === 'object' && data.restored_command.id) {
        setSlashArguments({ [data.restored_command.id]: { ...(data.restored_command.arguments || {}) } })
      } else {
        setSlashArguments({})
      }
      setIsSlashMenuOpen(false)
      if (Array.isArray(data.restored_attachments) && data.restored_attachments.length > 0) {
        setAttachedFiles(data.restored_attachments)
      }
      showToast({
        type: 'success',
        message: `已回退 ${Number(data.removed_count || 0)} 条消息${data.workspace_restored ? '并已恢复工作区文件快照' : ''}${restoredPrompt ? '，原提问已填回输入框' : ''}`,
      })
      if (restoredPrompt) {
        setTimeout(() => {
          const textarea = textareaRef.current
          if (textarea) {
            textarea.focus()
            textarea.setSelectionRange(textarea.value.length, textarea.value.length)
          }
        }, 50)
      }
      return true
    } catch (err) {
      showToast({
        type: 'error',
        message: err instanceof Error ? err.message : '回退会话失败',
      })
      return false
    } finally {
      setRewindingMessageId(null)
    }
  }

  const handleDeleteTurn = async (msg: ChatMessage) => {
    const botId = activeBotId
    if (!botId || rewindingMessageId || isBotBusy || isClearingHistory) return
    const targetMsgId = msg.metadata?.persisted_message_id || msg.id
    if (!targetMsgId) return
    setRewindingMessageId(msg.id)
    try {
      const resp = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/turns/delete`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message_id: targetMsgId }),
      })
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : '删除该轮问答失败')
      }
      bumpEntryFence(threadLedgerRef.current, botId)
      await loadBotHistory(botId, botRequestEpochRef.current)
      void loadBotDetails(botId, botRequestEpochRef.current)
      showToast({
        type: 'success',
        message: `已删除该轮问答（移除 ${Number(data.removed_count || 0)} 条消息），后续上下文已保留`,
      })
    } catch (err) {
      showToast({
        type: 'error',
        message: err instanceof Error ? err.message : '删除该轮问答失败',
      })
    } finally {
      setRewindingMessageId(null)
    }
  }

  // 资产右侧抽屉 / Tab
  const [activeTab, setActiveTab] = useState<AgentAssetTab>('prompt')
  const [isDrawerOpen, setIsDrawerOpen] = useState<boolean>(false)
  const [chatWidthMode, setChatWidthMode] = useState<'standard' | 'wide'>(() => {
    try {
      if (typeof localStorage !== 'undefined') {
        const saved = readAppStorage(localStorage, 'agent_chat_width_mode')
        if (saved === 'wide' || saved === 'standard') return saved
      }
    } catch {
      // Ignore storage access errors in restricted environments.
    }
    return 'standard'
  })
  useEffect(() => {
    try {
      if (typeof localStorage !== 'undefined') {
        writeAppStorage(localStorage, 'agent_chat_width_mode', chatWidthMode)
      }
    } catch {
      // Ignore storage access errors in restricted environments.
    }
  }, [chatWidthMode])
  const chatContainerWidthClass =
    chatWidthMode === 'wide'
      ? 'max-w-6xl'
      : isDrawerOpen
      ? 'max-w-4xl'
      : 'max-w-4xl 2xl:max-w-5xl'
  const [showTopologyModal, setShowTopologyModal] = useState<boolean>(false)

  // 响应式屏幕尺寸与抽屉自适应状态
  const [windowWidth, setWindowWidth] = useState<number>(() =>
    typeof window !== 'undefined' ? window.innerWidth : 1280
  )
  const isMobile = windowWidth < 1024
  const [isMobileListOpen, setIsMobileListOpen] = useState<boolean>(false)

  const [previewArtifact, setPreviewArtifact] = useState<PreviewableArtifactFile | null>(null)
  const [citationDrawerTarget, setCitationDrawerTarget] = useState<{
    kbId: string
    docId: string
    apiBase?: string
    chunkIndex: number | null
  } | null>(null)
  const {
    activeLiveBrowser,
    setActiveLiveBrowser,
    liveBrowserSessionId,
    setLiveBrowserSessionId,
    browserViewMode,
    setBrowserViewMode,
    lastOpenBrowserMode = 'pip',
    resetLastOpenBrowserMode,
    hasActiveLiveBrowser,
    startingLiveBrowser,
    startLiveBrowser,
    syncLiveBrowserStatus,
    handleCloseLiveBrowserBar,
    localBrowserInfo = {
      paired: false,
      connected: false,
      preferredBackend: 'auto' as BrowserBackendPreference,
      deviceLabel: '',
      extensionVersion: '',
      browserName: '',
    },
    localTaskStatus = null,
    startLocalBrowserTask,
    syncLocalTaskStatus,
  } = useAgentLiveBrowser({ activeBotId, isGenerating })

  const [sessionBrowserBackendOverride, setSessionBrowserBackendOverride] =
    useState<BrowserBackendPreference>('auto')
  useEffect(() => {
    setSessionBrowserBackendOverride('auto')
  }, [activeBotId])

  const rpBrowserMode = activeBot?.runtime_profile?.browser_mode
  const sandboxBrowserEnabled = Boolean(
    rpBrowserMode
      ? rpBrowserMode !== 'disabled'
      : activeBot?.runtime_profile?.browser_enabled
        && activeBot?.runtime_profile?.effective_browser_backend !== 'local',
  )
  const effectiveBrowserBackend = resolveFrontendBrowserBackend({
    requested: sessionBrowserBackendOverride,
    preferred: localBrowserInfo.preferredBackend,
    localConnected: localBrowserInfo.connected,
    sandboxEnabled: sandboxBrowserEnabled,
  })
  const activeDrawerBackend: 'local' | 'sandbox' =
    activeLiveBrowser?.session_id && !localTaskStatus?.active && effectiveBrowserBackend === 'sandbox'
      ? 'sandbox'
      : effectiveBrowserBackend === 'local' || Boolean(localTaskStatus?.active)
      ? 'local'
      : 'sandbox'
  const isLocalDrawerMode = activeDrawerBackend === 'local'
  const browserCapabilityAvailable =
    effectiveBrowserBackend !== 'none' || Boolean(activeLiveBrowser?.session_id)
  const browserSessionActive = isLocalDrawerMode
    ? Boolean(localTaskStatus?.active)
    : hasActiveLiveBrowser
  const browserTakeoverActive = isLocalDrawerMode
    ? Boolean(localTaskStatus?.paused)
    : Boolean(activeLiveBrowser?.takeover_active)
  const browserDrawerOpen = isLocalDrawerMode
    ? browserViewMode !== 'minimized'
    : Boolean(liveBrowserSessionId && browserViewMode !== 'minimized')

  const handleToggleOrStartLiveBrowser = () => {
    if (isLocalDrawerMode) {
      if (browserViewMode !== 'minimized') {
        setBrowserViewMode('minimized')
      } else if (localTaskStatus?.active) {
        setBrowserViewMode(lastOpenBrowserMode)
      } else if (startLocalBrowserTask) {
        void startLocalBrowserTask({ openMode: lastOpenBrowserMode }).then((res) => {
          if (!res.ok) {
            showToast({ type: 'error', message: res.error || '启动本机浏览器失败' })
          }
        })
      }
      return
    }
    if (activeLiveBrowser?.session_id) {
      const currentMode = liveBrowserSessionId ? browserViewMode : 'minimized'
      const nextMode = resolveNextBrowserViewMode(currentMode, lastOpenBrowserMode)
      if (nextMode !== 'minimized') {
        setLiveBrowserSessionId(activeLiveBrowser.session_id)
      }
      setBrowserViewMode(nextMode)
    } else {
      void startLiveBrowser({ takeover: true, openMode: lastOpenBrowserMode }).then((res) => {
        if (!res.ok) {
          showToast({ type: 'error', message: res.error || '启动隔离浏览器失败' })
        }
      })
    }
  }

  const autoOpenedHelpApprovalRef = useRef<string>('')
  useEffect(() => {
    const helpMsg = [...messages].reverse().find(
      (msg) =>
        msg.pendingApproval
        && msg.pendingApproval.kind === 'browser_help'
        && (!msg.pendingApproval.decision || msg.pendingApproval.decision === 'suspended'),
    )
    const helpApproval = helpMsg?.pendingApproval
    const liveSid = String(helpApproval?.payload?.live_session_id || '').trim()
    if (!helpApproval || !liveSid) return
    if (autoOpenedHelpApprovalRef.current === helpApproval.approval_id) return
    autoOpenedHelpApprovalRef.current = helpApproval.approval_id
    const helpBackend = String(helpApproval?.payload?.browser_backend || 'sandbox')
    if (helpBackend === 'local') {
      setBrowserViewMode('pip')
    } else {
      setLiveBrowserSessionId(liveSid)
      setBrowserViewMode('expanded')
    }
  }, [messages, setLiveBrowserSessionId, setBrowserViewMode])

  useEffect(() => {
    const handleResize = () => setWindowWidth(window.innerWidth)
    window.addEventListener('resize', handleResize)
    return () => window.removeEventListener('resize', handleResize)
  }, [])

  // 知识库管理状态 (Enterprise Knowledge Base / RAG)
  // 上传知识库文档
  // 图片点击大图全屏预览弹窗状态 (Image Lightbox)
  const [previewImage, setPreviewImage] = useState<{ url: string; name?: string } | null>(null)
  const [isReadOnlyMode, setIsReadOnlyMode] = useState<boolean>(() => {
    try {
      return typeof localStorage !== 'undefined' && readAppStorage(localStorage, 'agent_read_only_mode') === 'true'
    } catch {
      return false
    }
  })
  const [readOnlyLockState, setReadOnlyLockState] = useState<SessionReadOnlyLockState | null>(null)
  const effectiveReadOnlyMode = Boolean(readOnlyLockState?.effective_read_only || isReadOnlyMode)
  const readOnlyLockedByServer = Boolean(
    readOnlyLockState?.effective_read_only && !readOnlyLockState.can_unlock,
  )
  useEffect(() => {
    if (!activeBotId) {
      setReadOnlyLockState(null)
      return
    }
    let alive = true
    const controller = new AbortController()
    fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/read-only-lock`, {
      cache: 'no-store',
      signal: controller.signal,
    })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (!alive || !data || typeof data !== 'object') return
        const lock = data as SessionReadOnlyLockState
        setReadOnlyLockState(lock)
        if (lock.effective_read_only) {
          setIsReadOnlyMode(true)
        } else {
          setIsReadOnlyMode(false)
        }
      })
      .catch(() => {
        if (alive) setReadOnlyLockState(null)
      })
    return () => {
      alive = false
      controller.abort()
    }
  }, [activeBotId])

  const handleToggleReadOnlyMode = useCallback(async () => {
    if (readOnlyLockState?.effective_read_only && !readOnlyLockState.can_unlock) {
      showToast({
        type: 'info',
        message: readOnlyLockState.reason || '当前会话已由服务端策略锁定为只读模式，无法手动关闭',
      })
      return
    }
    const nextLocked = !effectiveReadOnlyMode
    if (!activeBotId) {
      setIsReadOnlyMode(nextLocked)
      return
    }
    try {
      const res = await fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/read-only-lock`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ locked: nextLocked }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        showToast({
          type: 'error',
          message: typeof data?.detail === 'string' ? data.detail : '更新只读安全锁失败',
        })
        return
      }
      const nextState = data as SessionReadOnlyLockState
      setReadOnlyLockState(nextState)
      setIsReadOnlyMode(Boolean(nextState.effective_read_only))
    } catch {
      showToast({ type: 'error', message: '网络异常，未能更新只读安全锁' })
    }
  }, [activeBotId, effectiveReadOnlyMode, readOnlyLockState, showToast])
  const [terminalOpen, setTerminalOpen] = useState(false)
  const [terminalExpanded, setTerminalExpanded] = useState(false)
  const [terminalConnected, setTerminalConnected] = useState(false)
  useEffect(() => {
    setTerminalOpen(false)
    setTerminalExpanded(false)
    setTerminalConnected(false)
  }, [activeBotId])
  const [showClearHistoryConfirm, setShowClearHistoryConfirm] = useState(false)

  useEffect(() => {
    try {
      if (typeof localStorage !== 'undefined') {
        writeAppStorage(localStorage, 'agent_read_only_mode', isReadOnlyMode ? 'true' : 'false')
      }
    } catch {
      // Ignore storage access errors
    }
  }, [isReadOnlyMode])

  // 监听键盘 Escape 键关闭大图预览与历史审批弹窗
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setPreviewImage(null)
        setPreviewArtifact(null)
        setShowApprovalHistory(false)
        setShowAutomationsDialog(false)
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [])

  const [isSavingBasePrompt, setIsSavingBasePrompt] = useState<boolean>(false)

  // 顶部「更多」菜单、能力模式切换器与报告导出状态
  const [showMoreMenu, setShowMoreMenu] = useState<boolean>(false)
  const [showModeMenu, setShowModeMenu] = useState<boolean>(false)
  const [showAutomationsDialog, setShowAutomationsDialog] = useState<boolean>(false)
  const [showHistorySearchDialog, setShowHistorySearchDialog] = useState<boolean>(false)
  const [showBranchSnapshotDialog, setShowBranchSnapshotDialog] = useState<boolean>(false)
  const [branchSnapshotInitialTab, setBranchSnapshotInitialTab] = useState<'workspace' | 'branches' | 'snapshots'>('workspace')
  const [showSubagentsDialog, setShowSubagentsDialog] = useState<boolean>(false)
  const [forkingMessageId, setForkingMessageId] = useState<string | null>(null)
  const [rewindingMessageId, setRewindingMessageId] = useState<string | null>(null)
  const [showRewindDialog, setShowRewindDialog] = useState<boolean>(false)
  const [rewindDialogInitial, setRewindDialogInitial] = useState<{
    messageId?: string
    turnsBack?: number
    restoreWorkspace?: boolean
  } | null>(null)
  const [isInlineEditingMessage, setIsInlineEditingMessage] = useState<boolean>(false)
  const lastEscapeAtRef = useRef<number>(0)
  const moreMenuRef = useRef<HTMLDivElement>(null)
  const modeMenuRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const onSelectBotEvent = (e: Event) => {
      const botId = String((e as CustomEvent<{ botId?: string }>).detail?.botId || '').trim()
      if (botId && bots.some((b) => b.id === botId)) {
        setActiveBotId(botId)
      }
    }
    const onOpenHistorySearchEvent = () => {
      if (activeBotId) {
        setShowMoreMenu(false)
        setShowHistorySearchDialog(true)
      }
    }
    window.addEventListener('nova:select-bot', onSelectBotEvent)
    window.addEventListener('nova:open-history-search', onOpenHistorySearchEvent)
    return () => {
      window.removeEventListener('nova:select-bot', onSelectBotEvent)
      window.removeEventListener('nova:open-history-search', onOpenHistorySearchEvent)
    }
  }, [activeBotId, bots])

  useEffect(() => {
    setShowModeMenu(false)
  }, [activeBotId])

  useEffect(() => {
    const handleClickOutside = (e: MouseEvent) => {
      if (moreMenuRef.current && !moreMenuRef.current.contains(e.target as Node)) {
        setShowMoreMenu(false)
      }
      if (modeMenuRef.current && !modeMenuRef.current.contains(e.target as Node)) {
        setShowModeMenu(false)
      }
    }
    const handleMenuEscape = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setShowMoreMenu(false)
        setShowModeMenu(false)
      }
    }
    document.addEventListener('mousedown', handleClickOutside)
    window.addEventListener('keydown', handleMenuEscape)
    return () => {
      document.removeEventListener('mousedown', handleClickOutside)
      window.removeEventListener('keydown', handleMenuEscape)
    }
  }, [])

  const [isExporting, setIsExporting] = useState<boolean>(false)

  const handleExportChat = async (format: 'markdown' | 'html') => {
    setShowMoreMenu(false)
    if (messages.length === 0) {
      showToast({ type: 'info', message: '当前会话暂无记录可供导出' })
      return
    }

    try {
      setIsExporting(true)
      showToast({
        type: 'info',
        message: `正在生成 ${format === 'markdown' ? 'Markdown' : 'HTML'} 格式排障报告...`,
      })

      const filename = await downloadWithAuth(`/api/agent/bots/${activeBotId}/export?format=${format}`)
      showToast({
        type: 'success',
        message: `报告「${filename || 'report'}」已生成并开始下载`,
      })
    } catch (err: any) {
      console.error('Export chat failed:', err)
      showToast({ type: 'error', message: `导出异常: ${err.message || '网络连接失败'}` })
    } finally {
      setIsExporting(false)
    }
  }

  const handlePreviewHtml = () => {
    setShowMoreMenu(false)
    if (messages.length === 0) {
      showToast({ type: 'info', message: '当前会话暂无记录可供预览' })
      return
    }
    openWithAuth(`/api/agent/bots/${activeBotId}/export?format=html&preview=true`).catch((error) =>
      showToast({ type: 'error', message: error.message || '预览失败' })
    )
  }

  // 编辑智能体资料弹窗 (名称、头像、描述、能力模式)
  const [isEditProfileModalOpen, setIsEditProfileModalOpen] = useState<boolean>(false)
  const [editProfileData, setEditProfileData] = useState<EditProfileFormData>({
    name: '',
    avatar: '🤖',
    description: '',
    service_scope: 'all',
    reasoning_effort: '',
  })
  const [isSavingProfile, setIsSavingProfile] = useState<boolean>(false)
  const [isSwitchingScope, setIsSwitchingScope] = useState<boolean>(false)

  // 复制反馈
  const [copiedCodeId, setCopiedCodeId] = useState<string | null>(null)
  const copyEpoch = useRef(0)
  const copyTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  useEffect(() => {
    copyEpoch.current++
    setCopiedCodeId(null)
    return () => { copyEpoch.current++; clearTimeout(copyTimer.current) }
  }, [activeBotId])

  // 弹窗状态
  const [isCreateBotModalOpen, setIsCreateBotModalOpen] = useState<boolean>(false)
  const [newBotData, setNewBotData] = useState<{ name: string; goal: string; avatar: string; service_scope: string }>({ name: '', goal: '', avatar: '🤖', service_scope: 'auto' })
  const [userSelectedAvatar, setUserSelectedAvatar] = useState<boolean>(false)
  const [botTemplates, setBotTemplates] = useState<any[]>([])
  const [selectedTemplateId, setSelectedTemplateId] = useState<string | null>(null)
  const [isCreatingBot, setIsCreatingBot] = useState<boolean>(false)
  const [createProgressStage, setCreateProgressStage] = useState<number>(0)
  const [isSkillModalOpen, setIsSkillModalOpen] = useState<boolean>(false)
  const [inspectingSkill, setInspectingSkill] = useState<ScriptSkillItem | null>(null)

  useEffect(() => {
    if (!isSkillModalOpen) return
    const handleEsc = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setIsSkillModalOpen(false)
    }
    window.addEventListener('keydown', handleEsc)
    return () => window.removeEventListener('keydown', handleEsc)
  }, [isSkillModalOpen])

  // 沉淀技能弹窗
  const [isSaveSkillModalOpen, setIsSaveSkillModalOpen] = useState<boolean>(false)
  const [extensionDialog, setExtensionDialog] = useState<{ connectionId?: string; packageId?: string; tab?: 'skill_package' | 'mcp'; draft?: { markdown: string; files: Record<string, string> } } | null>(null)
  const [editingScriptSkill, setEditingScriptSkill] = useState<ScriptSkillItem | null>(null)
  const [distillingMessageId, setDistillingMessageId] = useState<string | null>(null)
  const [distillingExperienceMessageId, setDistillingExperienceMessageId] = useState<string | null>(null)
  const [experienceDialogData, setExperienceDialogData] = useState<ExperienceDistillResult | null>(null)
  const [capturingEvalMessageId, setCapturingEvalMessageId] = useState<string | null>(null)
  const [skillDraftPayload, setSkillDraftPayload] = useState<{
    draft: ScriptSkillDraft
    securityScan: SkillSecurityScanReport | null
    astError: string | null
  } | null>(null)
  const [deletingScriptSkill, setDeletingScriptSkill] = useState<string | null>(null)
  const [deletingScriptBusy, setDeletingScriptBusy] = useState(false)
  const [deletingGuidelineId, setDeletingGuidelineId] = useState<string | null>(null)
  const [deletingMemoryKey, setDeletingMemoryKey] = useState<string | null>(null)
  const [deletingMetaBusy, setDeletingMetaBusy] = useState(false)
  const [pendingConfirm, setPendingConfirm] = useState<{ title: string; description: string; confirmLabel?: string } | null>(null)
  const confirmResolverRef = useRef<((confirmed: boolean) => void) | null>(null)
  const resolveConfirm = useCallback((result: boolean) => {
    const resolver = confirmResolverRef.current
    confirmResolverRef.current = null
    setPendingConfirm(null)
    resolver?.(result)
  }, [])
  const requestConfirm = useCallback(
    (options: { title: string; description: string; confirmLabel?: string }): Promise<boolean> => {
      if (confirmResolverRef.current) {
        confirmResolverRef.current(false)
        confirmResolverRef.current = null
      }
      return new Promise<boolean>((resolve) => {
        confirmResolverRef.current = resolve
        setPendingConfirm(options)
      })
    },
    [],
  )
  useEffect(() => () => resolveConfirm(false), [resolveConfirm])
  const createBotTimersRef = useRef<ReturnType<typeof setTimeout>[]>([])
  useEffect(() => {
    return () => {
      createBotTimersRef.current.forEach((timer) => clearTimeout(timer))
      createBotTimersRef.current = []
    }
  }, [])
  const [packagesRefresh, setPackagesRefresh] = useState(0)

  const [ownershipSubject, setOwnershipSubject] = useState('')

  const handleTransferOwnership = async () => {
    const subject = ownershipSubject.trim()
    if (!activeBotId || !subject) return
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}/ownership`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ owner_id: subject }),
      })
      const data = await res.json()
      if (!res.ok) throw new Error(data.detail || '转移失败')
      showToast({ type: 'success', message: '智能体所有权已转移' })
      setOwnershipSubject('')
      await fetchBots()
      await loadBotDetails(activeBotId)
    } catch (error: any) {
      showToast({ type: 'error', message: error.message || '转移失败' })
    }
  }


  // 二次确认删除智能体弹窗
  const [isDeleteConfirmModalOpen, setIsDeleteConfirmModalOpen] = useState<boolean>(false)
  const [deleteConfirmInput, setDeleteConfirmInput] = useState<string>('')
  const [isDeletingBot, setIsDeletingBot] = useState<boolean>(false)

  // @智能体协同指挥下拉
  const [isMentionDropdownOpen, setIsMentionDropdownOpen] = useState<boolean>(false)
  const [mentionFilter, setMentionFilter] = useState<string>('')
  const [selectedMentionIndex, setSelectedMentionIndex] = useState<number>(0)
  const [boundExtensions, setBoundExtensions] = useState<MentionExtensionItem[]>([])
  const [pinnedExtensions, setPinnedExtensions] = useState<MentionExtensionItem[]>([])
  const [sessionSharedKbs, setSessionSharedKbs] = useState<SessionSharedKbItem[]>([])
  const [sharedKbsRefresh, setSharedKbsRefresh] = useState(0)
  const [sessionKbOverride, setSessionKbOverride] = useState<SessionKnowledgeOverride>(
    DEFAULT_SESSION_KB_OVERRIDE,
  )
  const [isKnowledgePopoverOpen, setIsKnowledgePopoverOpen] = useState(false)
  const composerKnowledgeRef = useRef<HTMLDivElement>(null)
  const lastReadOnlyBotRef = useRef<string>('')
  const [isSlashMenuOpen, setIsSlashMenuOpen] = useState(false)
  const [selectedSlashIndex, setSelectedSlashIndex] = useState(0)
  const [slashArguments, setSlashArguments] = useState<Record<string, Record<string, string>>>({})
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const mentionDropdownRef = useRef<HTMLDivElement>(null)

  useLayoutEffect(() => {
    const textarea = textareaRef.current
    if (!textarea || !textarea.style || typeof textarea.scrollHeight !== 'number') return
    textarea.style.height = 'auto'
    textarea.style.height = `${Math.min(Math.max(textarea.scrollHeight, 44), 180)}px`
  }, [inputMessage])
  const [llmConfig, setLlmConfig] = useState<LLMConfigData>({
    provider: DEFAULT_PROVIDER_ID,
    model_name: DEFAULT_MODEL_NAME,
    base_url: DEFAULT_BASE_URL,
    temperature: 0.2,
    max_steps: 30,
    context_budget: 32000,
    max_context_turns: 25,
    summary_model_name: '',
    topic_idle_timeout_minutes: 240,
  })
  const [isAdminUser, setIsAdminUser] = useState(false)
  const [currentIdentity, setCurrentIdentity] = useState({ subject: '', authMode: '' })
  const [availableModelCatalog, setAvailableModelCatalog] = useState<{
    active_model_id?: string
    active_provider?: string
    active_model?: string
    active_reasoning_effort?: string
    models?: AvailableChatModel[]
    profiles: Array<{
      provider: string
      provider_name: string
      model_name: string
      models: string[]
      reasoning_effort?: string
      has_api_key?: boolean
      is_default?: boolean
    }>
  }>({ profiles: [] })
  const [availableModelsLoaded, setAvailableModelsLoaded] = useState(false)
  const [sessionModelOverrides, setSessionModelOverrides] = useState<Record<string, { model_id?: string; provider?: string; model_name?: string }>>(() => {
    try {
      const raw = typeof window !== 'undefined' ? window.sessionStorage.getItem('nova:session-model-overrides') : null
      return raw ? JSON.parse(raw) : {}
    } catch {
      return {}
    }
  })
  const [sessionReasoningOverrides, setSessionReasoningOverrides] = useState<Record<string, string>>(() => {
    try {
      const raw = typeof window !== 'undefined' ? window.sessionStorage.getItem('nova:session-reasoning-overrides') : null
      return raw ? JSON.parse(raw) : {}
    } catch {
      return {}
    }
  })
  const [isModelPopoverOpen, setIsModelPopoverOpen] = useState(false)
  const [isReasoningPopoverOpen, setIsReasoningPopoverOpen] = useState(false)
  const [isUpdatingQuickModel, setIsUpdatingQuickModel] = useState(false)
  const composerModelRef = useRef<HTMLDivElement>(null)
  const composerReasoningRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    fetch('/api/auth/me')
      .then((response) => response.ok ? response.json() : null)
      .then((data) => {
        if (!isCurrentPanel()) return
        setIsAdminUser(Boolean(data?.is_admin))
        setCurrentIdentity({ subject: data?.subject || '', authMode: data?.auth_mode || '' })
      })
      .catch(() => { if (isCurrentPanel()) setIsAdminUser(false) })
  }, [])

  const fetchAvailableModelsCatalog = useCallback(() => {
    fetch('/api/agent/models/available')
      .then((response) => response.ok ? response.json() : null)
      .then((data) => {
        if (!isCurrentPanel() || !data || !Array.isArray(data.profiles)) return
        setAvailableModelCatalog({
          active_model_id: data.active_model_id,
          active_provider: data.active_provider,
          active_model: data.active_model,
          active_reasoning_effort: data.active_reasoning_effort,
          models: Array.isArray(data.models) ? data.models : undefined,
          profiles: data.profiles,
        })
      })
      .catch(() => {})
      .finally(() => {
        if (isCurrentPanel()) setAvailableModelsLoaded(true)
      })
  }, [])

  useEffect(() => {
    fetchAvailableModelsCatalog()
    if (typeof window === 'undefined') return
    const onModelsUpdated = () => fetchAvailableModelsCatalog()
    window.addEventListener(MODELS_UPDATED_EVENT, onModelsUpdated)
    return () => window.removeEventListener(MODELS_UPDATED_EVENT, onModelsUpdated)
  }, [fetchAvailableModelsCatalog])

  useEffect(() => {
    if (!isModelPopoverOpen && !isReasoningPopoverOpen && !isKnowledgePopoverOpen) return
    const handleOutside = (event: MouseEvent) => {
      const target = event.target as Node | null
      if (isModelPopoverOpen && composerModelRef.current && target && !composerModelRef.current.contains(target)) {
        setIsModelPopoverOpen(false)
      }
      if (isReasoningPopoverOpen && composerReasoningRef.current && target && !composerReasoningRef.current.contains(target)) {
        setIsReasoningPopoverOpen(false)
      }
      if (isKnowledgePopoverOpen && composerKnowledgeRef.current && target && !composerKnowledgeRef.current.contains(target)) {
        setIsKnowledgePopoverOpen(false)
      }
    }
    document.addEventListener('mousedown', handleOutside)
    return () => document.removeEventListener('mousedown', handleOutside)
  }, [isModelPopoverOpen, isReasoningPopoverOpen, isKnowledgePopoverOpen])

  const activeQueuedSteers = useMemo(() => {
    const latestStreaming = [...messages].reverse().find((msg) => msg.isStreaming)
    return latestStreaming?.queuedSteers || []
  }, [messages])

  const activeQueuedFollowUps = useMemo(() => {
    const latestStreaming = [...messages].reverse().find((msg) => msg.isStreaming)
    return latestStreaming?.queuedFollowUps || []
  }, [messages])

  const activeSessionModel = activeBotId ? sessionModelOverrides[activeBotId] : undefined
  const activeSessionReasoning = activeBotId ? (sessionReasoningOverrides[activeBotId] || '') : ''
  const matchedSessionModel = activeSessionModel?.model_id
    ? availableModelCatalog.models?.find((m) => m.id === activeSessionModel.model_id)
    : undefined
  const assistantDefaultModelLabel =
    activeBot?.model_override?.model_name ||
    availableModelCatalog.active_model ||
    llmConfig.model_name ||
    DEFAULT_MODEL_NAME
  const assistantDefaultReasoning = (
    activeBot?.model_override?.reasoning_effort ||
    availableModelCatalog.active_reasoning_effort ||
    llmConfig.reasoning_effort ||
    'default'
  ) as string
  const effectiveBotModelName =
    matchedSessionModel?.display_name ||
    matchedSessionModel?.model_name ||
    activeSessionModel?.model_name ||
    assistantDefaultModelLabel
  const effectiveBotProvider =
    matchedSessionModel?.provider ||
    activeSessionModel?.provider ||
    activeBot?.model_override?.provider ||
    availableModelCatalog.active_provider ||
    llmConfig.provider ||
    DEFAULT_PROVIDER_ID
  const effectiveBotReasoning = (activeSessionReasoning || assistantDefaultReasoning) as string
  const hasExplicitReasoningOverride = Boolean(activeSessionReasoning)
  const hasExplicitModelOverride = Boolean(activeSessionModel?.model_id || activeSessionModel?.model_name)
  const canQuickEditModel = Boolean(activeBot && !isGenerating && !isUpdatingQuickModel)

  const REASONING_SHORT_LABELS: Record<string, string> = {
    default: '默认',
    off: '关闭',
    low: '轻度',
    medium: '中度',
    high: '深度',
  }

  const handleQuickUpdateModelOverride = useCallback(
    async (patch: { model_id?: string; provider?: string; model_name?: string; reasoning_effort?: string }) => {
      if (!activeBotId) return
      const botId = activeBotId
      if ('model_id' in patch || 'provider' in patch || 'model_name' in patch) {
        const nextId = (patch.model_id ?? '').trim()
        const nextModel = (patch.model_name ?? '').trim()
        const nextProv = (patch.provider ?? '').trim()
        setSessionModelOverrides((prev) => {
          const next = { ...prev }
          if (!nextId && !nextModel) {
            delete next[botId]
          } else {
            next[botId] = {
              ...(nextId ? { model_id: nextId } : {}),
              ...(nextProv ? { provider: nextProv } : {}),
              ...(nextModel ? { model_name: nextModel } : {}),
            }
          }
          try {
            window.sessionStorage.setItem('nova:session-model-overrides', JSON.stringify(next))
          } catch {}
          return next
        })
        setIsModelPopoverOpen(false)
        showToast({
          type: 'success',
          message: nextModel || nextId
            ? `当前会话已临时切换为 ${nextModel || nextId}（不影响助手默认配置）`
            : '当前会话已恢复跟随助手默认模型',
        })
      }
      if ('reasoning_effort' in patch) {
        const nextEffort = (patch.reasoning_effort ?? '').trim()
        setSessionReasoningOverrides((prev) => {
          const next = { ...prev }
          if (!nextEffort) {
            delete next[botId]
          } else {
            next[botId] = nextEffort
          }
          try {
            window.sessionStorage.setItem('nova:session-reasoning-overrides', JSON.stringify(next))
          } catch {}
          return next
        })
        setIsReasoningPopoverOpen(false)
        const label = nextEffort
          ? REASONING_SHORT_LABELS[nextEffort] || nextEffort
          : '跟随助手默认'
        showToast({ type: 'success', message: `当前会话思考强度已切换为「${label}」` })
      }
      setIsUpdatingQuickModel(false)
    },
    [activeBotId, showToast],
  )


  // 动态推荐指令刷新状态
  const [isRefreshingPrompts, setIsRefreshingPrompts] = useState<boolean>(false)

  const fetchBotTemplates = async () => {
    try {
      const res = await fetch('/api/agent/templates')
      const data = await res.json()
      if (isCurrentPanel() && data && data.templates) {
        setBotTemplates(data.templates)
      }
    } catch (e) {
      console.error('Failed to fetch bot templates:', e)
    }
  }

  // 初始化拉取智能体列表、LLM 配置与角色模板
  useEffect(() => {
    fetchBots({ refreshActiveRuns: false })
    fetchLlmConfig()
    fetchBotTemplates()
  }, [])

  // 切换智能体时拉取详情与历史，并记住上次选中的智能体
  useLayoutEffect(() => {
    if (activeBotId) {
      activeBotIdRef.current = activeBotId
      try {
        if (typeof localStorage !== 'undefined') {
          writeAppStorage(localStorage, 'agent_active_bot_id', activeBotId)
        }
      } catch {
        // Ignore storage errors in restricted environments.
      }
      const requestEpoch = ++botRequestEpochRef.current
      invalidateHistoryRequests()
      invalidateInteractionRequests()
      if (abortControllerRef.current) {
        abortControllerRef.current.abort()
        abortControllerRef.current = null
      }
      botSwitchAbortRef.current?.abort()
      botSwitchAbortRef.current = new AbortController()
      isHistoryLoadingRef.current = true
      setIsLoadingHistory(true)
      setHistoryLoadError(null)
      setIsGenerating(false)
      setIsStopping(false)
      historyDeleteControllerRef.current?.abort()
      historyDeleteControllerRef.current = null
      setIsClearingHistory(false)
      setIsStartingNewTopic(false)
      setIsUpdatingQuickModel(false)
      setIsSwitchingScope(false)
      const summaryBot = bots.find((item) => item.id === activeBotId)
      setActiveBot(summaryBot ? { ...summaryBot } : null)
      setIsRefreshingPrompts(false)
      setIsSavingBasePrompt(false)
      setIsSavingProfile(false)
      bumpEntryFence(threadLedgerRef.current, activeBotId)
      setMessages([])
      setDurableApprovals([])
      setPendingSecureForms([])
      approvalHistoryAbortRef.current?.abort()
      approvalHistoryAbortRef.current = null
      setApprovalHistory([])
      setShowApprovalHistory(false)
      setShowMoreMenu(false)
      setLoadingApprovalHistory(false)
      resolveConfirm(false)
      setHasMoreHistory(false)
      setTotalHistoryCount(0)
      setInputMessage('')
      setSlashArguments({})
      setIsSlashMenuOpen(false)
      resetAttachments()
      setBotFiles([])
      setIsLoadingFiles(false)
      setKnowledgeDocs([])
      setKnowledgeSearchQuery('')
      setKnowledgeSearchResults([])
      setHasSearchedKnowledge(false)
      setIsSearchingKnowledge(false)
      setIsLoadingKnowledge(false)
      setInspectingSkill(null)
      setIsSkillModalOpen(false)
      setIsSaveSkillModalOpen(false)
      setDeletingScriptSkill(null)
      setDeletingScriptBusy(false)
      setIsEditProfileModalOpen(false)
      setPreviewImage(null)
      setPreviewArtifact(null)
      setCitationDrawerTarget(null)
      loadBotDetails(activeBotId, requestEpoch)
      loadBotHistory(activeBotId, requestEpoch)
    }
  }, [activeBotId])

  // 创建智能体期间，屏蔽 ESC 键关闭窗口
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && isCreateBotModalOpen) {
        if (isCreatingBot) {
          e.preventDefault()
          e.stopPropagation()
        } else {
          setIsCreateBotModalOpen(false)
        }
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [isCreateBotModalOpen, isCreatingBot])


  const {
    slashCommands,
    slashCommandsLoading,
    slashCommandsError,
    slashQuery,
    filteredSlashCommands,
    activeSlashCommand,
    filteredMentionBots,
  } = useAgentCommandCatalog({
    activeBotId,
    packagesRefresh,
    identitySubject: currentIdentity.subject,
    authMode: currentIdentity.authMode,
    inputMessage,
    hasPendingQuestion: Boolean(pendingQuestion),
    bots,
    mentionFilter,
  })

  useEffect(() => {
    if (!activeBotId) {
      setBoundExtensions([])
      setPinnedExtensions([])
      return
    }
    const controller = new AbortController()
    let alive = true
    const token = getAccessToken()
    setPinnedExtensions([])
    void Promise.all([
      fetch('/api/extensions', { cache: 'no-store', signal: controller.signal }).then((r) => (r.ok ? r.json() : null)),
      fetch(`/api/extensions/bots/${encodeURIComponent(activeBotId)}/bindings`, { cache: 'no-store', signal: controller.signal }).then((r) => (r.ok ? r.json() : null)),
    ])
      .then(([cat, links]) => {
        if (!alive || token !== getAccessToken() || !cat?.assets || !links) return
        const ids = new Set<string>([...(links.personal || []), ...(links.templates || [])])
        const items: MentionExtensionItem[] = cat.assets
          .filter((a: any) => {
            if (!a || !a.enabled || !ids.has(a.id)) return false
            if (a.kind === 'mcp') return a.visibility === 'personal'
            if (a.kind === 'skill_package') return Boolean(a.install?.enabled)
            return false
          })
          .map((a: any) => ({
            id: String(a.id),
            name: String(a.name || a.id),
            kind: a.kind === 'mcp' ? 'mcp' : 'skill_package',
            description: String(a.config?.usage_instructions || a.config?.description || ''),
          }))
          .sort((a: MentionExtensionItem, b: MentionExtensionItem) => (a.kind === b.kind ? a.name.localeCompare(b.name) : a.kind === 'mcp' ? -1 : 1))
        setBoundExtensions(items)
      })
      .catch(() => {
        if (alive) setBoundExtensions([])
      })
    return () => {
      alive = false
      controller.abort()
    }
  }, [activeBotId, packagesRefresh])

  useEffect(() => {
    if (!activeBot?.id || lastReadOnlyBotRef.current === activeBot.id) return
    lastReadOnlyBotRef.current = activeBot.id
    if (typeof activeBot.capabilities?.default_read_only === 'boolean') {
      setIsReadOnlyMode(Boolean(activeBot.capabilities.default_read_only))
    }
  }, [activeBot?.id, activeBot?.capabilities?.default_read_only])

  const filteredMentionExtensions = useMemo(() => {
    const q = mentionFilter.trim().toLowerCase()
    const pinnedIds = new Set(pinnedExtensions.map((p) => `${p.kind}:${p.id}`))
    return boundExtensions.filter((item) => {
      if (pinnedIds.has(`${item.kind}:${item.id}`)) return false
      if (!q) return true
      return item.name.toLowerCase().includes(q) || (item.description || '').toLowerCase().includes(q)
    })
  }, [boundExtensions, mentionFilter, pinnedExtensions])

  const pinnedMcpIds = useMemo(
    () => pinnedExtensions.filter((item) => item.kind === 'mcp').map((item) => item.id),
    [pinnedExtensions],
  )
  const pinnedSkillIds = useMemo(
    () => pinnedExtensions.filter((item) => item.kind === 'skill_package').map((item) => item.id),
    [pinnedExtensions],
  )
  useEffect(() => {
    if (!activeBotId) {
      setSessionSharedKbs([])
      setSessionKbOverride(DEFAULT_SESSION_KB_OVERRIDE)
      setIsKnowledgePopoverOpen(false)
      return
    }
    const controller = new AbortController()
    let alive = true
    const token = getAccessToken()
    fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/knowledge/shared`, {
      cache: 'no-store',
      signal: controller.signal,
    })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (!alive || token !== getAccessToken() || !Array.isArray(data?.knowledge_bases)) return
        setSessionSharedKbs(data.knowledge_bases)
      })
      .catch(() => {
        if (alive) setSessionSharedKbs([])
      })
    return () => {
      alive = false
      controller.abort()
    }
  }, [activeBotId, sharedKbsRefresh])

  useEffect(() => {
    setSessionKbOverride(DEFAULT_SESSION_KB_OVERRIDE)
    setIsKnowledgePopoverOpen(false)
  }, [activeBotId])

  const activeSessionSharedKbs = useMemo(
    () => resolveEffectiveSharedKbs(sessionSharedKbs, sessionKbOverride),
    [sessionSharedKbs, sessionKbOverride],
  )
  const chatKnowledgePayload = useMemo(
    () => buildChatKnowledgePayload(sessionSharedKbs, sessionKbOverride),
    [sessionSharedKbs, sessionKbOverride],
  )
  const filteredMentionKbs = useMemo(() => {
    const q = mentionFilter.trim().toLowerCase()
    const activeIds = new Set(activeSessionSharedKbs.map((kb) => kb.kb_id))
    return sessionSharedKbs.filter((kb) => {
      if (activeIds.has(kb.kb_id)) return false
      if (!q) return true
      return kb.name.toLowerCase().includes(q) || (kb.description || '').toLowerCase().includes(q)
    })
  }, [sessionSharedKbs, activeSessionSharedKbs, mentionFilter])

  const handleToggleSessionSharedKb = useCallback((kbId: string) => {
    setSessionKbOverride((prev) => toggleSessionSharedKb(sessionSharedKbs, prev, kbId))
  }, [sessionSharedKbs])
  const handleTogglePrivateKb = useCallback(() => {
    setSessionKbOverride((prev) => ({ ...prev, includePrivateKb: !prev.includePrivateKb }))
  }, [])
  const handleResetSessionKnowledge = useCallback(() => {
    setSessionKbOverride(DEFAULT_SESSION_KB_OVERRIDE)
  }, [])
  const handleClearSessionKnowledge = useCallback(() => {
    setSessionKbOverride(clearAllSessionKnowledge(sessionSharedKbs))
  }, [sessionSharedKbs])

  const handlePinExtension = useCallback((item: MentionExtensionItem) => {
    setPinnedExtensions((prev) =>
      prev.some((p) => p.kind === item.kind && p.id === item.id) ? prev : [...prev, item].slice(0, 8),
    )
  }, [])
  const handleRemovePinnedExtension = useCallback((item: MentionExtensionItem) => {
    setPinnedExtensions((prev) => prev.filter((p) => !(p.kind === item.kind && p.id === item.id)))
  }, [])
  const handleClearPinnedExtensions = useCallback(() => setPinnedExtensions([]), [])

  const fetchBots = async (options?: { refreshActiveRuns?: boolean }) => {
    if (!isCurrentPanel()) return
    try {
      const res = await fetch('/api/agent/bots')
      if (!res.ok) return
      const data = await res.json()
      if (!isCurrentPanel()) return
      if (data.bots) {
        setBots(data.bots)
        if (!data.bots.some((b: BotSummary) => b.id === activeBotIdRef.current) && data.bots.length > 0) {
          let savedBotId: string | null = null
          try {
            savedBotId = typeof localStorage !== 'undefined'
              ? readAppStorage(localStorage, 'agent_active_bot_id')
              : null
          } catch {
            savedBotId = null
          }
          const savedBot = savedBotId ? data.bots.find((b: BotSummary) => b.id === savedBotId) : undefined
          const fallbackBot = savedBot || data.bots.find((b: BotSummary) => b.is_default) || data.bots[0]
          setIsLoadingHistory(true)
          setActiveBotId(fallbackBot.id)
        }
      }
      if (options?.refreshActiveRuns !== false) {
        fetchActiveRuns()
      }
    } catch (e) {
      console.error('Failed to fetch bots:', e)
    } finally {
      if (isCurrentPanel()) {
        setIsLoadingBots(false)
      }
    }
  }

  const fetchApprovalHistory = async (botId: string, requestEpoch = botRequestEpochRef.current) => {
    if (!isCurrentBotRequest(botId, requestEpoch)) return
    approvalHistoryAbortRef.current?.abort()
    const controller = new AbortController()
    approvalHistoryAbortRef.current = controller
    setLoadingApprovalHistory(true)
    try {
      const res = await fetch(
        `/api/agent/bots/${botId}/approvals?include_resolved=true&limit=20`,
        { signal: controller.signal },
      )
      if (!res.ok) return
      const data = await res.json().catch(() => ({}))
      if (!isCurrentBotRequest(botId, requestEpoch) || controller.signal.aborted) return
      const items = Array.isArray(data?.approvals) ? (data.approvals as ApprovalData[]) : []
      setApprovalHistory(items.filter((item) => item.decision && item.decision !== 'suspended'))
    } catch {
      // Best-effort approval history fetch.
    } finally {
      if (approvalHistoryAbortRef.current === controller) {
        approvalHistoryAbortRef.current = null
      }
      if (isCurrentBotRequest(botId, requestEpoch) && !controller.signal.aborted) {
        setLoadingApprovalHistory(false)
      }
    }
  }

  const fetchPendingSecureForms = async (botId: string, requestEpoch = botRequestEpochRef.current) => {
    if (!isCurrentBotRequest(botId, requestEpoch)) return
    const signal = botSwitchAbortRef.current?.signal
    try {
      const res = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/secure-forms`, { signal })
      if (!res.ok) return
      const data = await res.json().catch(() => ({}))
      if (!isCurrentBotRequest(botId, requestEpoch)) return
      const items = Array.isArray(data?.secure_forms)
        ? data.secure_forms
            .map((entry: unknown) => receiveSecureForm(entry))
            .filter((entry: AgentSecureFormData | null): entry is AgentSecureFormData => entry !== null)
        : []
      setPendingSecureForms(items)
    } catch {
      // ignore abort/transient errors during bot switch
    }
  }

  const fetchDurableApprovals = async (botId: string, requestEpoch = botRequestEpochRef.current) => {
    if (!isCurrentBotRequest(botId, requestEpoch)) return
    const signal = botSwitchAbortRef.current?.signal
    try {
      const res = await fetch(`/api/agent/bots/${botId}/approvals`, { signal })
      if (!res.ok) return
      const data = await res.json().catch(() => ({}))
      if (!isCurrentBotRequest(botId, requestEpoch)) return
      setDurableApprovals(Array.isArray(data?.approvals) ? data.approvals : [])
    } catch {
      // Best-effort durable approval hydration.
    }
  }

  const loadBotDetails = async (botId: string, requestEpoch = botRequestEpochRef.current) => {
    if (!isCurrentBotRequest(botId, requestEpoch)) return
    const signal = botSwitchAbortRef.current?.signal
    try {
      const res = await fetch(`/api/agent/bots/${botId}`, { signal })
      if (!res.ok) return
      const data = await res.json()
      if (data.bot && isCurrentBotRequest(botId, requestEpoch)) {
        setActiveBot(data.bot)
      }
      if (isCurrentBotRequest(botId, requestEpoch)) {
        fetchBotFiles(botId, requestEpoch)
        fetchKnowledgeDocs(botId, requestEpoch)
        void fetchDurableApprovals(botId, requestEpoch)
        void fetchPendingSecureForms(botId, requestEpoch)
      }
    } catch (e: any) {
      if (e?.name !== 'AbortError') {
        console.error('Failed to load bot details:', e)
      }
    } finally {
      console.debug('Bot details loaded:', botId)
    }
  }

  const {
    botFiles,
    setBotFiles,
    isLoadingFiles,
    setIsLoadingFiles,
    isCleaningFiles,
    fetchBotFiles,
    handleDeleteBotFile,
    handleBatchDeleteBotFiles,
    handleCleanupOrphanFiles,
    handleExportAllFiles,
  } = useAgentFiles({
    activeBotId,
    requestEpochRef: botRequestEpochRef,
    botSwitchAbortRef,
    isCurrentBotRequest,
    loadBotDetails,
    confirmAction: requestConfirm,
    showToast,
  })

  const {
    knowledgeDocs,
    setKnowledgeDocs,
    isLoadingKnowledge,
    setIsLoadingKnowledge,
    isReindexingKnowledge,
    isReparsingKnowledge,
    activeReparseJob,
    knowledgeSearchQuery,
    setKnowledgeSearchQuery,
    knowledgeSearchResults,
    setKnowledgeSearchResults,
    knowledgeSearchWarnings,
    knowledgeRetrievalStatus,
    knowledgeRetrievalSettings,
    isSavingRetrievalSettings,
    isSearchingKnowledge,
    setIsSearchingKnowledge,
    hasSearchedKnowledge,
    setHasSearchedKnowledge,
    fetchKnowledgeDocs,
    handleToggleKnowledgeDoc,
    handleDeleteKnowledgeDoc,
    handleRetryKnowledgeDoc,
    handleBatchDeleteKnowledgeDocs,
    handleReindexKnowledge,
    handleBatchReparseKnowledge,
    handleCancelReparseJob,
    handleSaveRetrievalSettings,
    handleTestSearchKnowledge,
  } = useAgentKnowledge({
    activeBotId,
    requestEpochRef: botRequestEpochRef,
    botSwitchAbortRef,
    isCurrentBotRequest,
    confirmAction: requestConfirm,
    showToast,
  })

  const enabledPrivateDocsCount = useMemo(
    () => knowledgeDocs.filter((doc) => doc.enabled !== false).length,
    [knowledgeDocs],
  )
  const hasKnowledgeOverride = useMemo(
    () => hasSessionKnowledgeOverride(sessionSharedKbs, sessionKbOverride, enabledPrivateDocsCount),
    [sessionSharedKbs, sessionKbOverride, enabledPrivateDocsCount],
  )

  const {
    consumeSSEStream,
    attachToActiveRunStream,
    loadBotHistory,
  } = useAgentRun({
    abortControllerRef,
    botSwitchAbortRef,
    isHistoryLoadingRef,
    requestEpochRef: botRequestEpochRef,
    isCurrentBotRequest,
    setIsGenerating,
    setIsLoadingHistory,
    setHistoryLoadError,
    setMessages,
    setActiveRunsMap,
    markActiveRunChange,
    lastTerminalRunRef,
    threadLedgerRef,
    fetchActiveRuns,
    scheduleStreamRecovery,
    cancelStreamRecovery,
    fetchBotFiles,
    loadBotDetails,
    fetchBots,
    historyRequestSequenceRef,
    historyRetryTimerRef,
    invalidateHistoryRequests,
    userScrolledUpRef,
    messagesContainerRef,
    scrollToBottom,
    pinToBottomIfFollowing,
    revokeDetachedPreviewUrls,
    setShowScrollBottom,
    setHasMoreHistory,
    setTotalHistoryCount,
  })

  const {
    isResolvingApproval,
    submittingQuestionId,
    submittingSecureFormId,
    invalidateInteractionRequests,
    handleApprovalDecision,
    handleQuestionResponse,
    handleSecureFormSubmit,
  } = useAgentInteractions({
    activeBotId,
    requestEpochRef: botRequestEpochRef,
    isCurrentBotRequest,
    isStopping,
    historyDeleteControllerRef,
    questionSubmissionRef,
    approvalSubmissionRef,
    activeRunsMap,
    setMessages,
    attachResumedRun: (botId, resumedRunId) => {
      if (!isCurrentBotRequest(botId, botRequestEpochRef.current)) return
      const placeholderId = `ast-${Date.now()}`
      recordLiveWrite(threadLedgerRef.current, botId, placeholderId)
      setMessages((previous) => [
        ...previous,
        {
          id: placeholderId,
          role: 'assistant',
          content: '',
          isStreaming: true,
          streamStatus: 'executing',
          currentStep: 1,
          startTime: Date.now(),
        },
      ])
      setIsGenerating(true)
      void fetchActiveRuns()
      void attachToActiveRunStream(botId, placeholderId, resumedRunId)
    },
    onDurableDecisionSettled: (botId, approvalId, decision) => {
      if (decision) {
        setDurableApprovals((previous) =>
          previous.map((item) =>
            item.approval_id === approvalId ? { ...item, decision } : item,
          ),
        )
      }
      void fetchDurableApprovals(botId, botRequestEpochRef.current)
      if (showApprovalHistory) {
        void fetchApprovalHistory(botId, botRequestEpochRef.current)
      }
    },
    onSecureFormSettled: (botId, formId) => {
      setPendingSecureForms((previous) => previous.filter((item) => item.form_id !== formId))
      void fetchPendingSecureForms(botId, botRequestEpochRef.current)
    },
    showToast,
  })

  const {
    handleRegenerate,
    handleSendMessage,
    handleStopGeneration,
    handleClearHistory,
    handleNewTopic,
  } = useAgentChat({
    activeBotId,
    inputMessage,
    attachedFiles,
    slashArguments,
    slashCommands,
    messages,
    activeRunsMap,
    isBotBusy,
    isStopping,
    isClearingHistory,
    isStartingNewTopic,
    readOnlyMode: effectiveReadOnlyMode,
    browserBackend: sessionBrowserBackendOverride,
    pinnedMcpIds,
    pinnedSkillIds,
    onClearPinnedExtensions: handleClearPinnedExtensions,
    selectedSharedKbIds: chatKnowledgePayload.selected_shared_kb_ids,
    includePrivateKb: chatKnowledgePayload.include_private_kb,
    sessionModelId: activeSessionModel?.model_id,
    sessionReasoningEffort: activeSessionReasoning || undefined,
    onResetSessionKnowledge: handleResetSessionKnowledge,
    onRewindCommand: (opts) => {
      if (!messages.some((m) => m.role === 'user')) {
        showToast({ type: 'info', message: '当前没有可回退的对话记录' })
        return
      }
      setRewindDialogInitial({
        turnsBack: opts.turns,
        restoreWorkspace: opts.restoreWorkspace,
      })
      setShowRewindDialog(true)
    },
    lastAssistantMessageId,
    requestEpochRef: botRequestEpochRef,
    abortControllerRef,
    historyDeleteControllerRef,
    lastTerminalRunRef,
    threadLedgerRef,
    userScrolledUpRef,
    isCurrentPanel,
    isCurrentBotRequest,
    invalidateHistoryRequests,
    invalidateInteractionRequests,
    markActiveRunChange,
    consumeSSEStream,
    fetchActiveRuns,
    scheduleStreamRecovery,
    loadBotDetails,
    loadBotHistory,
    revokeDetachedPreviewUrls,
    setMessages,
    setInputMessage,
    setAttachedFiles,
    setSlashMenuOpen: setIsSlashMenuOpen,
    setSlashArguments,
    setIsGenerating,
    setActiveRunsMap,
    setIsStopping,
    setIsClearingHistory,
    setIsStartingNewTopic,
    setShowScrollBottom,
    setHasMoreHistory,
    setTotalHistoryCount,
    showToast,
  })

  const handleForkBeforeMessage = async ({
    messageId,
    uiMessageId,
    fallbackPrompt,
    fallbackAttachments,
    fallbackCommand,
    autoSendText,
  }: {
    messageId: string
    uiMessageId: string
    fallbackPrompt: string
    fallbackAttachments?: AttachmentData[]
    fallbackCommand?: NonNullable<ChatMessage['metadata']>['command']
    autoSendText?: string
  }): Promise<boolean> => {
    const botId = activeBotId
    if (!botId || rewindingMessageId || isBotBusy || isClearingHistory) return false
    setRewindingMessageId(uiMessageId || messageId)
    try {
      const resp = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/branches/fork`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          from_message_id: messageId,
          capture_workspace: true,
          include_target: false,
        }),
      })
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : '安全分叉失败')
      }
      bumpEntryFence(threadLedgerRef.current, botId)
      await loadBotHistory(botId, botRequestEpochRef.current)
      void loadBotDetails(botId, botRequestEpochRef.current)
      const branchName = String(data?.branch?.name || '新分支')
      if (autoSendText !== undefined) {
        const slashArgsOverride = fallbackCommand?.id
          ? { [fallbackCommand.id]: { ...(fallbackCommand.arguments || {}) } }
          : undefined
        setRewindingMessageId(null)
        showToast({
          type: 'success',
          message: `已分叉到「${branchName}」（原对话已完整保留）`,
        })
        return await handleSendMessage(autoSendText, undefined, {
          attachmentsOverride: fallbackAttachments || [],
          slashArgumentsOverride: slashArgsOverride,
          preserveComposerDraft: true,
        })
      }
      if (fallbackPrompt) {
        setInputMessage(fallbackPrompt)
      }
      if (fallbackCommand?.id) {
        setSlashArguments({ [fallbackCommand.id]: { ...(fallbackCommand.arguments || {}) } })
      } else {
        setSlashArguments({})
      }
      setIsSlashMenuOpen(false)
      if (fallbackAttachments && fallbackAttachments.length > 0) {
        setAttachedFiles(fallbackAttachments)
      }
      showToast({
        type: 'success',
        message: `已安全分叉到「${branchName}」（原对话已完整保留）${fallbackPrompt ? '，原提问已填回输入框' : ''}`,
      })
      if (fallbackPrompt) {
        setTimeout(() => {
          const textarea = textareaRef.current
          if (textarea) {
            textarea.focus()
            textarea.setSelectionRange(textarea.value.length, textarea.value.length)
          }
        }, 50)
      }
      return true
    } catch (err) {
      showToast({
        type: 'error',
        message: err instanceof Error ? err.message : '安全分叉失败',
      })
      return false
    } finally {
      setRewindingMessageId(null)
    }
  }

  const handleInlineEditResend = async (
    msg: ChatMessage,
    nextContent: string,
    mode: 'rewind' | 'fork',
  ): Promise<boolean> => {
    const botId = activeBotId
    if (!botId || rewindingMessageId || isBotBusy || isClearingHistory) return false
    const targetMsgId = msg.metadata?.persisted_message_id || msg.id
    if (!targetMsgId) return false
    if (mode === 'fork') {
      return await handleForkBeforeMessage({
        messageId: targetMsgId,
        uiMessageId: msg.id,
        fallbackPrompt: msg.content,
        fallbackAttachments: msg.attachments,
        fallbackCommand: msg.metadata?.command,
        autoSendText: nextContent,
      })
    }
    setRewindingMessageId(msg.id)
    try {
      const resp = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/rewind`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          message_id: targetMsgId,
          restore_workspace: false,
        }),
      })
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : '改写前撤回失败')
      }
      bumpEntryFence(threadLedgerRef.current, botId)
      await loadBotHistory(botId, botRequestEpochRef.current)
      void loadBotDetails(botId, botRequestEpochRef.current)
      const slashArgsOverride = msg.metadata?.command?.id
        ? { [msg.metadata.command.id]: { ...(msg.metadata.command.arguments || {}) } }
        : undefined
      setRewindingMessageId(null)
      return await handleSendMessage(nextContent, undefined, {
        attachmentsOverride: msg.attachments || [],
        slashArgumentsOverride: slashArgsOverride,
        preserveComposerDraft: true,
      })
    } catch (err) {
      showToast({
        type: 'error',
        message: err instanceof Error ? err.message : '改写并重发失败',
      })
      return false
    } finally {
      setRewindingMessageId(null)
    }
  }

  useEffect(() => {
    setShowRewindDialog(false)
    setRewindDialogInitial(null)
    setShowSubagentsDialog(false)
    lastEscapeAtRef.current = 0
  }, [activeBotId])

  useEffect(() => {
    const onDoubleEscape = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.isComposing || e.repeat) return
      if (
        !activeBotId
        || !messages.some((m) => m.role === 'user')
        || isBotBusy
        || isClearingHistory
        || Boolean(rewindingMessageId)
        || showRewindDialog
        || showBranchSnapshotDialog
        || showSubagentsDialog
        || showHistorySearchDialog
        || showAutomationsDialog
        || showApprovalHistory
        || showTopologyModal
        || showClearHistoryConfirm
        || isCreateBotModalOpen
        || isSkillModalOpen
        || isSlashMenuOpen
        || isMentionDropdownOpen
        || Boolean(previewImage)
        || Boolean(previewArtifact)
        || showMoreMenu
        || showModeMenu
        || isInlineEditingMessage
      ) {
        lastEscapeAtRef.current = 0
        return
      }
      const activeEl = document.activeElement as HTMLElement | null
      if (activeEl) {
        const tag = activeEl.tagName.toLowerCase()
        if (activeEl === textareaRef.current) {
          if (inputMessage.trim() !== '') {
            lastEscapeAtRef.current = 0
            return
          }
        } else if (tag === 'input' || tag === 'textarea' || tag === 'select' || activeEl.isContentEditable) {
          lastEscapeAtRef.current = 0
          return
        }
      }
      const now = Date.now()
      if (now - lastEscapeAtRef.current <= 450) {
        lastEscapeAtRef.current = 0
        e.preventDefault()
        setRewindDialogInitial({ turnsBack: 1, restoreWorkspace: false })
        setShowRewindDialog(true)
      } else {
        lastEscapeAtRef.current = now
      }
    }
    window.addEventListener('keydown', onDoubleEscape)
    return () => window.removeEventListener('keydown', onDoubleEscape)
  }, [
    activeBotId,
    messages,
    isBotBusy,
    isClearingHistory,
    rewindingMessageId,
    showRewindDialog,
    showBranchSnapshotDialog,
    showSubagentsDialog,
    showHistorySearchDialog,
    showAutomationsDialog,
    showApprovalHistory,
    showTopologyModal,
    showClearHistoryConfirm,
    isCreateBotModalOpen,
    isSkillModalOpen,
    isSlashMenuOpen,
    isMentionDropdownOpen,
    previewImage,
    previewArtifact,
    showMoreMenu,
    showModeMenu,
    isInlineEditingMessage,
    inputMessage,
  ])

  const handleSteerRun = useCallback(async (text: string, mode: 'steer' | 'follow_up' = 'steer'): Promise<boolean> => {
    const trimmed = text.trim()
    if (!trimmed || !activeBotId || isStopping) return false
    const botId = activeBotId
    const epoch = botRequestEpochRef.current
    const isFollowUp = mode === 'follow_up'
    try {
      const res = await fetch(`/api/agent/bots/${botId}/steer`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message: trimmed, mode }),
      })
      const payload = await res.json().catch(() => ({}))
      if (!isCurrentBotRequest(botId, epoch)) return false
      if (!res.ok || payload?.success === false) {
        showToast({
          type: 'error',
          message: payload?.detail || (isFollowUp ? '排队后续指令失败，当前任务可能已结束' : '补充指令注入失败，当前任务可能已结束'),
        })
        return false
      }
      showToast({
        type: 'info',
        message: isFollowUp
          ? '已加入后续队列，将在本轮自然完成后自动接续执行'
          : '已注入补充指令，将在当前步骤完成后生效',
      })
      return true
    } catch (err: any) {
      if (isCurrentBotRequest(botId, epoch)) {
        showToast({
          type: 'error',
          message: err?.message || (isFollowUp ? '排队后续指令发送失败' : '补充指令发送失败'),
        })
      }
      return false
    }
  }, [activeBotId, isStopping, showToast])

  const {
    handleInputChange,
    handleInputKeyDown,
    handleComposerSubmit,
    handleSelectSlashCommand,
    handleSelectMentionBot,
    handleSelectMentionKb,
    handleSelectMentionExtension,
    handleStartMention,
  } = useAgentComposer({
    activeBotId,
    inputMessage,
    pendingQuestion,
    isGenerating,
    hasAttachments: attachedFiles.length > 0,
    submittingQuestionId,
    requestEpochRef: botRequestEpochRef,
    textareaRef,
    mentionDropdownRef,
    isSlashMenuOpen,
    selectedSlashIndex,
    filteredSlashCommands,
    isMentionDropdownOpen,
    selectedMentionIndex,
    filteredMentionBots,
    filteredMentionKbs,
    filteredMentionExtensions,
    onSelectMentionKb: (kb) => handleToggleSessionSharedKb(kb.kb_id),
    onPinExtension: handlePinExtension,
    setInputMessage,
    setIsSlashMenuOpen,
    setSelectedSlashIndex,
    setIsMentionDropdownOpen,
    setSelectedMentionIndex,
    setMentionFilter,
    canSubmit: () => isCurrentPanel() && !isStopping && !historyDeleteControllerRef.current,
    isCurrentBotRequest,
    handleSendMessage,
    submitQuestionReply: (question, text) => handleQuestionResponse(question, 'reply', { text }),
    onReplyWithAttachments: () => showToast({ type: 'info', message: '回复提问时不能附带文件，请先移除附件' }),
    isBotBusy,
    onSteerRun: handleSteerRun,
  })

  const fetchLlmConfig = async () => {
    try {
      const res = await fetch('/api/agent/config')
      const data = await res.json()
      if (isCurrentPanel() && data.config) {
        setLlmConfig(data.config)
      }
    } catch (e) {
      console.error('Failed to fetch llm config:', e)
    }
  }

  const handleCreateBot = async () => {
    if (!newBotData.name.trim()) {
      showToast({ type: 'warning', message: '请填写智能体名称' })
      return
    }
    if (isCreatingBot) return

    setIsCreatingBot(true)
    setCreateProgressStage(1)

    // 阶段进度展示，提供清晰的智能体构建进度感知
    createBotTimersRef.current.forEach((timer) => clearTimeout(timer))
    const timer1 = setTimeout(() => {
      setCreateProgressStage(2)
    }, 700)
    const timer2 = setTimeout(() => {
      setCreateProgressStage(3)
    }, 1500)
    createBotTimersRef.current = [timer1, timer2]

    try {
      const payload: any = {
        name: newBotData.name.trim(),
        goal: newBotData.goal.trim(),
        avatar: newBotData.avatar || '🤖',
        service_scope: newBotData.service_scope || 'auto',
      }
      if (selectedTemplateId) {
        const tmpl = botTemplates.find((t) => t.id === selectedTemplateId)
        if (tmpl && tmpl.name === newBotData.name.trim()) {
          payload.description = tmpl.description
          payload.base_prompt = tmpl.base_prompt
          payload.suggested_prompts = tmpl.suggested_prompts
        }
      }
      const res = await fetch('/api/agent/bots', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      const data = await res.json()
      if (res.ok && data.success) {
        clearTimeout(timer1)
        clearTimeout(timer2)
        setCreateProgressStage(4)
        // 稍作停顿让用户看到完成反馈
        await new Promise((r) => setTimeout(r, 600))
        showToast({ type: 'success', message: `🎉 专属智能体「${data.bot.name}」已创建就绪！` }, 3500)
        setIsCreateBotModalOpen(false)
        setNewBotData({ name: '', goal: '', avatar: '🤖', service_scope: 'auto' })
        setUserSelectedAvatar(false)
        setSelectedTemplateId(null)
        setIsCreatingBot(false)
        setCreateProgressStage(0)
        await fetchBots()
        setActiveBotId(data.bot.id)
      } else {
        clearTimeout(timer1)
        clearTimeout(timer2)
        setIsCreatingBot(false)
        setCreateProgressStage(0)
        showToast({ type: 'warning', message: data.detail || '创建失败，请稍后重试' })
      }
    } catch (e: any) {
      clearTimeout(timer1)
      clearTimeout(timer2)
      setIsCreatingBot(false)
      setCreateProgressStage(0)
      showToast({ type: 'warning', message: e.message || '网络异常，请重试' })
    }
  }

  // 触发二次确认删除弹窗
  const handleDeleteActiveBot = () => {
    if (!activeBot || activeBot.is_default || activeBot.readonly_definition) {
      showToast({ type: 'warning', message: '默认助手受系统内置保护，不可删除' })
      return
    }
    setDeleteConfirmInput('')
    setIsDeleteConfirmModalOpen(true)
  }

  // 二次确认执行彻底删除智能体并清理全部关联数据
  const handleConfirmDeleteActiveBot = async () => {
    if (!activeBot || activeBot.is_default || activeBot.readonly_definition) return
    if (deleteConfirmInput.trim() !== activeBot.name.trim()) {
      showToast({ type: 'warning', message: '输入的智能体名称不匹配' })
      return
    }

    setIsDeletingBot(true)
    try {
      const res = await fetch(`/api/agent/bots/${activeBot.id}`, { method: 'DELETE' })
      const data = await res.json()
      if (res.ok && data.success) {
        showToast({ type: 'success', message: `智能体「${activeBot.name}」及其全部关联数据已彻底清理删除` }, 3000)
        setIsDeleteConfirmModalOpen(false)
        setDeleteConfirmInput('')
        setIsDrawerOpen(false)
        await fetchBots()
        const nextDefault = bots.find((b) => b.id !== activeBot.id && b.is_default) || bots.find((b) => b.id !== activeBot.id)
        if (nextDefault) setActiveBotId(nextDefault.id)
      } else {
        showToast({ type: 'error', message: data.detail || '删除智能体失败' })
      }
    } catch (e: any) {
      showToast({ type: 'error', message: e.message || '网络异常' })
    } finally {
      setIsDeletingBot(false)
    }
  }

  const handleRefreshSuggestedPrompts = async () => {
    if (!activeBotId || isRefreshingPrompts) return
    const botId = activeBotId
    const requestEpoch = botRequestEpochRef.current
    setIsRefreshingPrompts(true)
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}/suggested-prompts`, {
        method: 'POST',
      })
      const data = await res.json()
      if (res.ok && data.success && data.suggested_prompts) {
        if (!isCurrentBotRequest(botId, requestEpoch)) return
        setActiveBot((prev: any) => ({
          ...prev,
          suggested_prompts: data.suggested_prompts,
        }))
        showToast({ type: 'success', message: '已根据智能体人设换一批全新推荐问题！' }, 2000)
      } else {
        showToast({ type: 'warning', message: data.detail || '刷新推荐失败' })
      }
    } catch {
      showToast({ type: 'warning', message: '网络异常' })
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) setIsRefreshingPrompts(false)
    }
  }

  const handleDeleteGuideline = async (gId: string) => {
    setDeletingMetaBusy(true)
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}/guidelines/${gId}`, { method: 'DELETE' })
      if (res.ok) {
        showToast({ type: 'success', message: '准则已删除' })
        setDeletingGuidelineId(null)
        loadBotDetails(activeBotId)
      } else {
        showToast({ type: 'error', message: await extractApiError(res, '删除准则失败') })
      }
    } catch {
      showToast({ type: 'error', message: '删除失败' })
    } finally {
      setDeletingMetaBusy(false)
    }
  }

  const [memoryTombstones, setMemoryTombstones] = useState<MemoryTombstoneItem[]>([])

  const fetchMemoryTombstones = useCallback(async (botId: string) => {
    if (!botId) {
      setMemoryTombstones((prev) => (prev.length === 0 ? prev : []))
      return
    }
    const token = getAccessToken()
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/memory/tombstones`,
        { cache: 'no-store' },
      )
      if (!res.ok) return
      const data = await res.json()
      if (panelLifetimeRef.current.mounted && activeBotIdRef.current === botId && token === getAccessToken()) {
        const nextList = Array.isArray(data?.tombstones) ? (data.tombstones as MemoryTombstoneItem[]) : []
        setMemoryTombstones((prev) => (prev.length === 0 && nextList.length === 0 ? prev : nextList))
      }
    } catch {
      // Fail-open
    }
  }, [])

  const handleClearMemoryTombstone = async (key: string): Promise<boolean> => {
    if (!activeBotId || !key) return false
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/memory/tombstones/${encodeURIComponent(key)}`,
        { method: 'DELETE' },
      )
      if (res.ok) {
        showToast({ type: 'success', message: `已解除记忆「${key}」的遗忘屏蔽，助手可重新记住该信息` })
        void fetchMemoryTombstones(activeBotId)
        return true
      }
      showToast({ type: 'error', message: await extractApiError(res, '解除遗忘屏蔽失败') })
      void fetchMemoryTombstones(activeBotId)
      return false
    } catch {
      showToast({ type: 'error', message: '解除遗忘屏蔽失败' })
      void fetchMemoryTombstones(activeBotId)
      return false
    }
  }

  const handleDeleteMemory = async (key: string) => {
    setDeletingMetaBusy(true)
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}/memory/${encodeURIComponent(key)}`, {
        method: 'DELETE',
      })
      if (res.ok) {
        showToast({ type: 'success', message: `记忆 [${key}] 已删除` })
        setDeletingMemoryKey(null)
        loadBotDetails(activeBotId)
        void fetchMemoryTombstones(activeBotId)
      } else {
        showToast({ type: 'error', message: await extractApiError(res, '删除记忆失败') })
      }
    } catch {
      showToast({ type: 'error', message: '删除失败' })
    } finally {
      setDeletingMetaBusy(false)
    }
  }

  const handleBatchDeleteGuidelines = async (guidelineIds: string[]): Promise<boolean> => {
    const uniqueIds = Array.from(new Set(guidelineIds.filter(Boolean)))
    if (!activeBotId || uniqueIds.length === 0) return false
    const ok = await requestConfirm({
      title: `批量删除 ${uniqueIds.length} 条行为准则？`,
      description: '删除选中准则后不可恢复，智能体后续对话将不再遵循这些规则。',
      confirmLabel: '确认批量删除',
    })
    if (!ok) return false
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}/guidelines/batch-delete`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ guideline_ids: uniqueIds }),
      })
      if (res.ok) {
        const data = await res.json()
        showToast({ type: 'success', message: `已批量删除 ${data.deleted_count ?? uniqueIds.length} 条准则` })
        loadBotDetails(activeBotId)
        return true
      }
      showToast({ type: 'error', message: await extractApiError(res, '批量删除准则失败') })
    } catch {
      showToast({ type: 'error', message: '批量删除准则失败' })
    }
    return false
  }

  const handleBatchDeleteMemories = async (keys: string[]): Promise<boolean> => {
    const uniqueKeys = Array.from(new Set(keys.filter(Boolean)))
    if (!activeBotId || uniqueKeys.length === 0) return false
    const ok = await requestConfirm({
      title: `批量删除 ${uniqueKeys.length} 条长期记忆？`,
      description: '删除选中记忆后不可恢复，智能体将不再携带这些上下文信息。',
      confirmLabel: '确认批量删除',
    })
    if (!ok) return false
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}/memories/batch-delete`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ keys: uniqueKeys }),
      })
      if (res.ok) {
        const data = await res.json()
        showToast({ type: 'success', message: `已批量删除 ${data.deleted_count ?? uniqueKeys.length} 条记忆` })
        loadBotDetails(activeBotId)
        void fetchMemoryTombstones(activeBotId)
        return true
      }
      showToast({ type: 'error', message: await extractApiError(res, '批量删除记忆失败') })
    } catch {
      showToast({ type: 'error', message: '批量删除记忆失败' })
    }
    return false
  }

  const [evolutionProposals, setEvolutionProposals] = useState<EvolutionProposalItem[]>([])
  const [busyProposalId, setBusyProposalId] = useState<string | null>(null)
  const [resumableCheckpoint, setResumableCheckpoint] = useState<ResumableCheckpoint | null>(null)
  const [consolidationHistory, setConsolidationHistory] = useState<MemoryConsolidationHistoryItem[]>([])
  const [patrolConfig, setPatrolConfig] = useState<PatrolConfig | null>(null)
  const [proactiveSuggestions, setProactiveSuggestions] = useState<ProactiveSuggestionItem[]>([])
  const [busySuggestionId, setBusySuggestionId] = useState<string | null>(null)
  const [isRunningPatrol, setIsRunningPatrol] = useState(false)
  const prevGeneratingForEvoRef = useRef<boolean>(false)

  const fetchConsolidationHistory = useCallback(async (botId: string) => {
    if (!botId) {
      setConsolidationHistory((prev) => (prev.length === 0 ? prev : []))
      return
    }
    const token = getAccessToken()
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/memory/consolidate/history?limit=5`,
        { cache: 'no-store' },
      )
      if (!res.ok) return
      const data = await res.json()
      if (panelLifetimeRef.current.mounted && activeBotIdRef.current === botId && token === getAccessToken()) {
        const nextList = Array.isArray(data?.history) ? (data.history as MemoryConsolidationHistoryItem[]) : []
        setConsolidationHistory((prev) => (prev.length === 0 && nextList.length === 0 ? prev : nextList))
      }
    } catch {
      // Fail-open
    }
  }, [])

  const fetchBotPatrol = useCallback(async (botId: string) => {
    if (!botId) {
      setPatrolConfig((prev) => (prev === null ? prev : null))
      setProactiveSuggestions((prev) => (prev.length === 0 ? prev : []))
      return
    }
    const token = getAccessToken()
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/patrol`,
        { cache: 'no-store' },
      )
      if (!res.ok) return
      const data = await res.json()
      if (panelLifetimeRef.current.mounted && activeBotIdRef.current === botId && token === getAccessToken()) {
        if (data?.config && typeof data.config === 'object') {
          setPatrolConfig(data.config as PatrolConfig)
        }
        const nextList = Array.isArray(data?.suggestions) ? (data.suggestions as ProactiveSuggestionItem[]) : []
        setProactiveSuggestions((prev) => (prev.length === 0 && nextList.length === 0 ? prev : nextList))
      }
    } catch {
      // Fail-open
    }
  }, [])

  const fetchResumableCheckpoint = useCallback(async (botId: string) => {
    if (!botId) {
      setResumableCheckpoint((prev) => (prev === null ? prev : null))
      return
    }
    const token = getAccessToken()
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/checkpoints/latest`,
        { cache: 'no-store' },
      )
      if (!res.ok) return
      const data = await res.json()
      if (panelLifetimeRef.current.mounted && activeBotIdRef.current === botId && token === getAccessToken()) {
        const ckpt = data?.checkpoint && typeof data.checkpoint === 'object' ? (data.checkpoint as ResumableCheckpoint) : null
        setResumableCheckpoint((prev) => (prev === null && ckpt === null ? prev : ckpt))
      }
    } catch {
      // Fail-open: checkpoint discovery is optional metadata.
    }
  }, [])

  const fetchEvolutionProposals = useCallback(async (botId: string) => {
    if (!botId) {
      setEvolutionProposals((prev) => (prev.length === 0 ? prev : []))
      return
    }
    const token = getAccessToken()
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/evolution/proposals?status=pending&limit=10`,
        { cache: 'no-store' },
      )
      if (!res.ok) return
      const data = await res.json()
      if (panelLifetimeRef.current.mounted && activeBotIdRef.current === botId && token === getAccessToken()) {
        const nextList = Array.isArray(data?.proposals) ? data.proposals : []
        setEvolutionProposals((prev) => (prev.length === 0 && nextList.length === 0 ? prev : nextList))
      }
    } catch {
      // Fail-open: evolution proposals are optional background hints.
    }
  }, [])

  useEffect(() => {
    setEvolutionProposals((prev) => (prev.length === 0 ? prev : []))
    setResumableCheckpoint((prev) => (prev === null ? prev : null))
    setConsolidationHistory((prev) => (prev.length === 0 ? prev : []))
    setMemoryTombstones((prev) => (prev.length === 0 ? prev : []))
    setPatrolConfig((prev) => (prev === null ? prev : null))
    setProactiveSuggestions((prev) => (prev.length === 0 ? prev : []))
    if (activeBotId) {
      void fetchEvolutionProposals(activeBotId)
      void fetchResumableCheckpoint(activeBotId)
      void fetchConsolidationHistory(activeBotId)
      void fetchMemoryTombstones(activeBotId)
      void fetchBotPatrol(activeBotId)
    }
  }, [activeBotId, fetchEvolutionProposals, fetchResumableCheckpoint, fetchConsolidationHistory, fetchMemoryTombstones, fetchBotPatrol])

  useEffect(() => {
    const wasGenerating = prevGeneratingForEvoRef.current
    prevGeneratingForEvoRef.current = isGenerating
    if (wasGenerating && !isGenerating && activeBotId) {
      const botId = activeBotId
      const timer = setTimeout(() => {
        if (panelLifetimeRef.current.mounted && activeBotIdRef.current === botId) {
          void fetchEvolutionProposals(botId)
          void fetchResumableCheckpoint(botId)
        }
      }, 600)
      return () => clearTimeout(timer)
    }
    return undefined
  }, [isGenerating, activeBotId, fetchEvolutionProposals, fetchResumableCheckpoint])

  const handleResumeCheckpoint = async (checkpoint: ResumableCheckpoint, messageId: string) => {
    const botId = activeBotId
    if (!botId || !checkpoint?.run_id || isBotBusy || isClearingHistory) return
    const requestEpoch = botRequestEpochRef.current
    const requestToken = getAccessToken()
    const assistantMsgId = `ast-resume-${Date.now()}`
    const controller = new AbortController()
    abortControllerRef.current = controller
    invalidateHistoryRequests()
    setIsGenerating(true)
    markActiveRunChange(botId)
    setResumableCheckpoint(null)
    const placeholderMessage: ChatMessage = {
      id: assistantMsgId,
      role: 'assistant',
      content: '',
      thought: '',
      codeBlocks: [],
      executionLogs: [],
      isStreaming: true,
      streamStatus: 'thinking',
      currentStep: Math.max(1, (checkpoint.step_number || 0) + 1),
      startTime: Date.now(),
      timestamp: new Date().toISOString(),
    }
    try {
      const response = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/runs/${encodeURIComponent(checkpoint.run_id)}/resume`,
        {
          method: 'POST',
          signal: controller.signal,
        },
      )
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}))
        throw new Error(
          typeof errorData.detail === 'string'
            ? errorData.detail
            : `HTTP ${response.status}`,
        )
      }
      if (!isCurrentBotRequest(botId, requestEpoch) || requestToken !== getAccessToken()
        || abortControllerRef.current !== controller) {
        await response.body?.cancel().catch(() => undefined)
        return
      }
      if (threadLedgerRef.current) {
        recordTombstone(threadLedgerRef.current, botId, messageId)
        recordLiveWrite(threadLedgerRef.current, botId, assistantMsgId)
      }
      setMessages((previous) =>
        previous.map((message) => (message.id === messageId ? placeholderMessage : message)),
      )
      await consumeSSEStream(response, assistantMsgId, botId, controller)
    } catch (error: any) {
      if (error?.name !== 'AbortError' && isCurrentBotRequest(botId, requestEpoch)
        && requestToken === getAccessToken() && abortControllerRef.current === controller) {
        showToast({ type: 'error', message: error?.message || '从断点继续执行失败' })
        void fetchResumableCheckpoint(botId)
      }
    } finally {
      if (abortControllerRef.current === controller) {
        abortControllerRef.current = null
        setIsGenerating(false)
      }
    }
  }

  const handleAcceptEvolutionProposal = useCallback(async (proposalId: string) => {
    if (!activeBotId) return
    setBusyProposalId(proposalId)
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/evolution/proposals/${encodeURIComponent(proposalId)}/accept`,
        { method: 'POST' },
      )
      if (res.ok) {
        const data = await res.json()
        setEvolutionProposals((prev) => prev.filter((item) => item.proposal_id !== proposalId))
        showToast({ type: 'success', message: `已采纳技能「${data?.skill?.name || ''}」` })
        loadBotDetails(activeBotId)
      } else {
        showToast({ type: 'error', message: await extractApiError(res, '采纳技能提案失败') })
      }
    } catch {
      showToast({ type: 'error', message: '采纳技能提案失败' })
    } finally {
      setBusyProposalId(null)
    }
  }, [activeBotId, loadBotDetails, showToast])

  const handleDismissEvolutionProposal = useCallback(async (proposalId: string) => {
    if (!activeBotId) return
    setBusyProposalId(proposalId)
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/evolution/proposals/${encodeURIComponent(proposalId)}/dismiss`,
        { method: 'POST' },
      )
      if (res.ok) {
        const data = await res.json()
        const days = data?.proposal?.backoff_days
        setEvolutionProposals((prev) => prev.filter((item) => item.proposal_id !== proposalId))
        showToast({
          type: 'info',
          message: days ? `已静默当前会话，${days} 天内暂不再提醒` : '已静默当前会话',
        })
      } else {
        showToast({ type: 'error', message: await extractApiError(res, '关闭提案失败') })
      }
    } catch {
      showToast({ type: 'error', message: '关闭提案失败' })
    } finally {
      setBusyProposalId(null)
    }
  }, [activeBotId, showToast])

  const handleConsolidateMemories = async (dryRun: boolean): Promise<MemoryConsolidationReport | null> => {
    if (!activeBotId) return null
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/memory/consolidate?dry_run=${dryRun ? 'true' : 'false'}`,
        { method: 'POST' },
      )
      if (!res.ok) {
        showToast({ type: 'error', message: await extractApiError(res, '整理记忆失败') })
        return null
      }
      const data = await res.json()
      const report: MemoryConsolidationReport = {
        before_count: Number(data.before_count || 0),
        after_count: Number(data.after_count || 0),
        l1_deduped: Number(data.l1_deduped || 0),
        l1_expired: Number(data.l1_expired || 0),
        l2_clustered: Number(data.l2_clustered || 0),
        l3_merged: Number(data.l3_merged || 0),
        l3_backed_off: Boolean(data.l3_backed_off),
        deleted_keys: Array.isArray(data.deleted_keys) ? data.deleted_keys : [],
        updated_keys: Array.isArray(data.updated_keys) ? data.updated_keys : [],
        dry_run: Boolean(data.dry_run),
        history_id: typeof data.history_id === 'string' ? data.history_id : undefined,
        undoable: Boolean(data.undoable),
      }
      if (!dryRun) {
        showToast({
          type: 'success',
          message: `整理完成：${report.before_count} → ${report.after_count} 条记忆`,
        })
        loadBotDetails(activeBotId)
        void fetchConsolidationHistory(activeBotId)
      }
      return report
    } catch {
      showToast({ type: 'error', message: '整理记忆失败' })
      return null
    }
  }

  const handleUndoConsolidation = async (historyId: string): Promise<boolean> => {
    if (!activeBotId || !historyId) return false
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/memory/consolidate/${encodeURIComponent(historyId)}/undo`,
        { method: 'POST' },
      )
      if (!res.ok) {
        showToast({ type: 'error', message: await extractApiError(res, '撤销整理失败') })
        return false
      }
      const data = await res.json()
      showToast({
        type: 'success',
        message: `已撤销上次整理：恢复 ${Number(data.restored_count || 0)} 条，回滚 ${Number(data.reverted_count || 0)} 条`,
      })
      loadBotDetails(activeBotId)
      void fetchConsolidationHistory(activeBotId)
      void fetchMemoryTombstones(activeBotId)
      return true
    } catch {
      showToast({ type: 'error', message: '撤销整理失败' })
      return false
    }
  }

  const handleSavePatrolConfig = async (patch: { enabled: boolean; interval_minutes: number; focus: string }): Promise<boolean> => {
    if (!activeBotId) return false
    try {
      const res = await fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/patrol`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(patch),
      })
      if (!res.ok) {
        showToast({ type: 'error', message: await extractApiError(res, '保存巡检配置失败') })
        return false
      }
      const data = await res.json()
      if (data?.config) setPatrolConfig(data.config as PatrolConfig)
      showToast({ type: 'success', message: patch.enabled ? '已启用定时只读巡检' : '已保存巡检配置' })
      return true
    } catch {
      showToast({ type: 'error', message: '保存巡检配置失败' })
      return false
    }
  }

  const handleRunPatrolNow = async () => {
    if (!activeBotId || isRunningPatrol) return
    setIsRunningPatrol(true)
    try {
      const res = await fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/patrol/run`, {
        method: 'POST',
      })
      if (!res.ok) {
        showToast({ type: 'error', message: await extractApiError(res, '执行巡检失败') })
        return
      }
      const data = await res.json()
      if (data?.config) setPatrolConfig(data.config as PatrolConfig)
      if (Array.isArray(data?.suggestions)) setProactiveSuggestions(data.suggestions as ProactiveSuggestionItem[])
      const createdCount = Array.isArray(data?.created) ? data.created.length : 0
      showToast({
        type: createdCount > 0 ? 'success' : 'info',
        message: createdCount > 0 ? `巡检完成，发现 ${createdCount} 条待关注建议` : '巡检完成，暂无新增异常或建议',
      })
    } catch {
      showToast({ type: 'error', message: '执行巡检失败' })
    } finally {
      setIsRunningPatrol(false)
    }
  }

  const handleAcceptSuggestion = async (suggestion: ProactiveSuggestionItem) => {
    if (!activeBotId) return
    setBusySuggestionId(suggestion.suggestion_id)
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/suggestions/${encodeURIComponent(suggestion.suggestion_id)}/accept`,
        { method: 'POST' },
      )
      if (!res.ok) {
        showToast({ type: 'error', message: await extractApiError(res, '处理建议失败') })
        return
      }
      setProactiveSuggestions((prev) => prev.filter((item) => item.suggestion_id !== suggestion.suggestion_id))
      await handleSendMessage(suggestion.ask || suggestion.title)
    } catch {
      showToast({ type: 'error', message: '处理建议失败' })
    } finally {
      setBusySuggestionId(null)
    }
  }

  const handleDismissSuggestion = async (suggestionId: string) => {
    if (!activeBotId) return
    setBusySuggestionId(suggestionId)
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/suggestions/${encodeURIComponent(suggestionId)}/dismiss`,
        { method: 'POST' },
      )
      if (!res.ok) {
        showToast({ type: 'error', message: await extractApiError(res, '忽略建议失败') })
        return
      }
      setProactiveSuggestions((prev) => prev.filter((item) => item.suggestion_id !== suggestionId))
      showToast({ type: 'info', message: '已忽略该建议，后续巡检不再重复提醒' })
    } catch {
      showToast({ type: 'error', message: '忽略建议失败' })
    } finally {
      setBusySuggestionId(null)
    }
  }

  const latestUndoableConsolidation = useMemo(
    () => consolidationHistory.find((item) => item.status === 'applied') || null,
    [consolidationHistory],
  )

  const handleSaveBotConfig = async (patch: Record<string, any>): Promise<boolean> => {
    if (!activeBotId) return false
    const botId = activeBotId
    const requestEpoch = botRequestEpochRef.current
    try {
      const res = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(patch),
      })
      const data = await res.json().catch(() => ({}))
      if (!isCurrentBotRequest(botId, requestEpoch)) return false
      if (!res.ok) {
        showToast({ type: 'error', message: typeof data?.detail === 'string' ? data.detail : '保存智能体配置失败' })
        return false
      }
      if (data.bot) {
        setActiveBot(data.bot)
        setBots((prev) => prev.map((b) => (b.id === data.bot.id ? { ...b, ...data.bot } : b)))
      } else {
        void loadBotDetails(botId)
      }
      if (typeof patch?.capabilities?.default_read_only === 'boolean') {
        setIsReadOnlyMode(Boolean(patch.capabilities.default_read_only))
      }
      showToast({ type: 'success', message: '智能体配置已保存并生效' })
      return true
    } catch (e: any) {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        showToast({ type: 'error', message: e?.message || '保存失败，请检查网络' })
      }
      return false
    }
  }

  const handleSaveBasePrompt = async (newPrompt: string) => {
    if (!activeBotId) return
    const botId = activeBotId
    const requestEpoch = botRequestEpochRef.current
    if (activeBot?.readonly_definition) {
      showToast({ type: 'warning', message: '内置智能体基础设定受系统保护，不可修改' })
      return
    }
    setIsSavingBasePrompt(true)
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ base_prompt: newPrompt }),
      })
      const data = await res.json()
      if (!isCurrentBotRequest(botId, requestEpoch)) return
      if (res.ok) {
        showToast({ type: 'success', message: '智能体人设与提示词已更新！' })
        if (data.bot) {
          setActiveBot(data.bot)
        } else {
          loadBotDetails(activeBotId)
        }
        fetchBots()
      } else {
        showToast({ type: 'warning', message: data.detail || '保存提示词失败' })
      }
    } catch (e: any) {
      showToast({ type: 'warning', message: e.message || '网络异常' })
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) setIsSavingBasePrompt(false)
    }
  }

  const handleOpenEditProfileModal = () => {
    if (!activeBot || activeBot.readonly_definition) {
      showToast({ type: 'info', message: '内置智能体信息受保护，不可编辑' })
      return
    }
    setEditProfileData({
      name: activeBot.name || '',
      avatar: activeBot.avatar || '🤖',
      description: activeBot.description || '',
      service_scope: (activeBot.service_scope || 'all').toLowerCase(),
      reasoning_effort: activeBot.model_override?.reasoning_effort || '',
    })
    setIsEditProfileModalOpen(true)
  }

  const handleSaveProfile = async () => {
    if (!activeBotId || activeBot?.readonly_definition) return
    const botId = activeBotId
    const requestEpoch = botRequestEpochRef.current
    if (!editProfileData.name.trim()) {
      showToast({ type: 'warning', message: '智能体名称不能为空' })
      return
    }
    setIsSavingProfile(true)
    try {
      const nextOverride: Record<string, any> = { ...(activeBot?.model_override || {}) }
      delete nextOverride.api_key_masked
      delete nextOverride.has_api_key
      if (editProfileData.reasoning_effort) {
        nextOverride.reasoning_effort = editProfileData.reasoning_effort
      } else {
        delete nextOverride.reasoning_effort
      }
      const res = await fetch(`/api/agent/bots/${activeBotId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: editProfileData.name.trim(),
          avatar: editProfileData.avatar.trim() || '🤖',
          description: editProfileData.description.trim(),
          service_scope: editProfileData.service_scope || 'all',
          ...(Object.keys(nextOverride).length > 0
            ? { model_override: nextOverride }
            : { clear_model_override: true }),
        }),
      })
      const data = await res.json()
      if (!isCurrentBotRequest(botId, requestEpoch)) return
      if (res.ok) {
        showToast({ type: 'success', message: '智能体资料已更新！' })
        setIsEditProfileModalOpen(false)
        if (data.bot) {
          setActiveBot(data.bot)
          setBots((prev) =>
            prev.map((item) =>
              item.id === botId
                ? {
                    ...item,
                    name: data.bot.name ?? item.name,
                    avatar: data.bot.avatar ?? item.avatar,
                    description: data.bot.description ?? item.description,
                    service_scope: data.bot.service_scope ?? item.service_scope,
                  }
                : item,
            ),
          )
        } else {
          loadBotDetails(activeBotId)
        }
        fetchBots()
      } else {
        showToast({ type: 'warning', message: data.detail || '保存失败' })
      }
    } catch (e: any) {
      showToast({ type: 'warning', message: e.message || '网络异常' })
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) setIsSavingProfile(false)
    }
  }

  const handleQuickSwitchServiceScope = async (nextScope: string) => {
    if (!activeBotId || isSwitchingScope) return
    if (activeBot?.readonly_definition || activeBot?.permissions?.can_edit_definition === false) return
    const normalized = (nextScope || 'all').trim().toLowerCase()
    const current = (activeBot?.service_scope || 'all').trim().toLowerCase()
    if (normalized === current) return
    const botId = activeBotId
    const requestEpoch = botRequestEpochRef.current
    setIsSwitchingScope(true)
    try {
      const res = await fetch(`/api/agent/bots/${botId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ service_scope: normalized }),
      })
      const data = await res.json()
      if (!isCurrentBotRequest(botId, requestEpoch)) return
      if (res.ok && data.bot) {
        setActiveBot(data.bot)
        setBots((prev) =>
          prev.map((item) =>
            item.id === botId
              ? { ...item, service_scope: data.bot.service_scope || normalized }
              : item,
          ),
        )
        const modeLabel =
          normalized === 'none'
            ? '轻量对话模式'
            : normalized === 'all'
            ? '全量业务模式'
            : `指定业务域 (${normalized})`
        showToast({ type: 'success', message: `已切换为${modeLabel}，下一轮即刻生效` })
      } else {
        showToast({ type: 'warning', message: data.detail || '模式切换失败' })
      }
    } catch (e: any) {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        showToast({ type: 'warning', message: e.message || '模式切换失败' })
      }
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) setIsSwitchingScope(false)
    }
  }
  const handleDeleteSkill = async (skillName: string) => {
    if (deletingScriptBusy) return
    const botId = activeBotId
    const at = botRequestEpochRef.current
    setDeletingScriptBusy(true)
    try {
      const res = await fetch(`/api/agent/bots/${activeBotId}/script-skills/${encodeURIComponent(skillName)}`, {
        method: 'DELETE',
      })
      if (res.ok) {
        showToast({ type: 'success', message: `技能 [${skillName}] 已删除` })
        if (isCurrentBotRequest(botId, at)) { setDeletingScriptSkill(null); loadBotDetails(botId); fetchBots() }
      } else throw new Error('删除失败')
    } catch {
      if (isCurrentBotRequest(botId, at)) showToast({ type: 'error', message: '删除失败' })
    } finally { if (isCurrentBotRequest(botId, at)) setDeletingScriptBusy(false) }
  }
  const generatePackageDraft = async (skill: ScriptSkillItem) => {
    const botId = activeBotId
    const at = botRequestEpochRef.current
    try {
      const response = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/script-skills/${encodeURIComponent(skill.name)}/package-draft?revision=${skill.revision}`)
      const value = await response.json()
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '无法生成草稿')
      if (isCurrentBotRequest(botId, at)) setExtensionDialog({ tab: 'skill_package', draft: value })
    } catch (cause) { if (isCurrentBotRequest(botId, at)) showToast({ type: 'error', message: cause instanceof Error ? cause.message : '无法生成草稿' }) }
  }

  const handleDistillSkill = async (msg: ChatMessage) => {
    if (!activeBotId || distillingMessageId) return
    const botAtStart = activeBotId
    const epochAtStart = botRequestEpochRef.current
    const idx = messages.findIndex((item) => item.id === msg.id)
    let pairedUserPrompt = ''
    if (idx > 0) {
      for (let i = idx - 1; i >= 0; i--) {
        if (messages[i].role === 'user' && messages[i].content.trim()) {
          pairedUserPrompt = messages[i].content.trim()
          break
        }
      }
    }
    setDistillingMessageId(msg.id)
    try {
      const resp = await fetch(`/api/agent/bots/${encodeURIComponent(botAtStart)}/script-skills/distill`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          user_prompt: pairedUserPrompt,
          assistant_content: msg.content || '',
          code_blocks: (msg.codeBlocks || []).map((b) => ({
            step: b.step,
            code: b.code,
            status: b.status || null,
          })),
        }),
      })
      const data = await resp.json()
      if (!resp.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : '提炼技能草案失败')
      }
      if (!isCurrentBotRequest(botAtStart, epochAtStart)) return
      setEditingScriptSkill(null)
      setSkillDraftPayload({
        draft: data.draft as ScriptSkillDraft,
        securityScan: (data.security_scan || null) as SkillSecurityScanReport | null,
        astError: typeof data.ast_error === 'string' ? data.ast_error : null,
      })
      setIsSaveSkillModalOpen(true)
    } catch (err: any) {
      showToast({ type: 'error', message: err?.message || '提炼脚本技能草案失败' })
    } finally {
      setDistillingMessageId((curr) => (curr === msg.id ? null : curr))
    }
  }

  const findPairedUserPrompt = (msgId: string): string => {
    const idx = messages.findIndex((item) => item.id === msgId)
    if (idx > 0) {
      for (let i = idx - 1; i >= 0; i--) {
        if (messages[i].role === 'user' && messages[i].content.trim()) {
          return messages[i].content.trim()
        }
      }
    }
    return ''
  }

  const handleDistillExperience = async (msg: ChatMessage) => {
    if (!activeBotId || distillingExperienceMessageId) return
    const botAtStart = activeBotId
    const epochAtStart = botRequestEpochRef.current
    const pairedUserPrompt = findPairedUserPrompt(msg.id)
    setDistillingExperienceMessageId(msg.id)
    try {
      const resp = await fetch(`/api/agent/bots/${encodeURIComponent(botAtStart)}/experience/distill`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          user_prompt: pairedUserPrompt,
          assistant_content: msg.content || '',
          code_blocks: (msg.codeBlocks || []).map((b) => ({
            step: b.step,
            code: b.code,
            status: b.status || null,
          })),
        }),
      })
      const data = await resp.json()
      if (!resp.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : '提炼经验失败')
      }
      if (!isCurrentBotRequest(botAtStart, epochAtStart)) return
      setExperienceDialogData({
        skill_draft: data.skill_draft || null,
        guidelines: Array.isArray(data.guidelines) ? data.guidelines : [],
        memories: Array.isArray(data.memories) ? data.memories : [],
        knowledge_doc: data.knowledge_doc || null,
      })
    } catch (err: any) {
      showToast({ type: 'error', message: err?.message || '提炼三库经验失败' })
    } finally {
      setDistillingExperienceMessageId((curr) => (curr === msg.id ? null : curr))
    }
  }

  const handleCaptureEvalCase = async (msg: ChatMessage) => {
    if (!activeBotId || capturingEvalMessageId) return
    const botAtStart = activeBotId
    const pairedUserPrompt = findPairedUserPrompt(msg.id)
    const expectedTools = Array.from(
      new Set(
        (msg.codeBlocks || [])
          .map((b) => (((b as { tool_name?: string }).tool_name) || '').trim())
          .filter(Boolean),
      ),
    )
    setCapturingEvalMessageId(msg.id)
    try {
      const resp = await fetch('/api/agent/evals/cases/capture', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          bot_id: botAtStart,
          source_message_id: msg.id,
          prompt: pairedUserPrompt,
          assistant_content: msg.content || '',
          expected_tools: expectedTools,
          baseline_metrics: msg.metadata?.metrics || {},
        }),
      })
      const data = await resp.json()
      if (!resp.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : '收录评测用例失败')
      }
      showToast({
        type: 'success',
        message: '已收录至「系统配置 → 评测回放」用例集',
      })
    } catch (err: any) {
      showToast({ type: 'error', message: err?.message || '收录评测用例失败' })
    } finally {
      setCapturingEvalMessageId((curr) => (curr === msg.id ? null : curr))
    }
  }

  const copyToClipboard = async (text: string, id: string) => {
    const at = copyEpoch.current
    clearTimeout(copyTimer.current)
    setCopiedCodeId(null)
    const ok = await copyText(text)
    if (at !== copyEpoch.current) return
    if (ok) {
      setCopiedCodeId(id)
      copyTimer.current = setTimeout(() => setCopiedCodeId(null), 2000)
      if (id.endsWith('-diag')) {
        showToast({ type: 'success', message: '已复制排障定位信息' })
      }
    } else {
      showToast({ type: 'error', message: '复制失败，请检查剪贴板权限后重试' })
    }
  }
  return (
    <div className="flex h-full w-full overflow-hidden bg-slate-50 dark:bg-slate-950 relative">
      {/* 移动端智能体抽屉遮罩 (Backdrop) */}
      {isMobile && isMobileListOpen && (
        <div
          onClick={() => setIsMobileListOpen(false)}
          className="fixed inset-0 bg-slate-900/60 backdrop-blur-xs z-40 lg:hidden animate-in fade-in duration-200"
        />
      )}

      {/* 1. 左侧智能体列表栏 (类似微信/WhatsApp风格的会话抽屉，移动端适配轻巧滑出抽屉) */}
      <aside
        className={`border-r border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 flex flex-col shrink-0 transition-transform duration-200 ${
          isMobile
            ? `fixed inset-y-0 left-0 z-50 w-72 max-w-[85vw] shadow-2xl ${
                isMobileListOpen ? 'translate-x-0' : '-translate-x-full'
              }`
            : 'w-64 lg:w-72 h-full'
        }`}
      >
        <div className="h-14 shrink-0 px-3.5 border-b border-slate-200 dark:border-slate-800 flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <div className="h-7 w-7 rounded-lg bg-blue-600/10 text-blue-600 dark:text-blue-400 flex items-center justify-center shrink-0">
              <Bot className="h-4 w-4" />
            </div>
            <span className="text-xs font-bold text-slate-800 dark:text-slate-100 truncate">智能助手</span>
            {runningBotsCount > 0 && (
              <button
                type="button"
                aria-label="仅看运行中的智能体"
                aria-pressed={onlyRunningBots}
                onClick={() => setOnlyRunningBots((prev) => !prev)}
                title={onlyRunningBots ? '显示全部状态的智能体' : `有 ${runningBotsCount} 个智能体正在运行，点击仅查看运行中`}
                className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[10px] font-mono font-semibold border transition-colors cursor-pointer shrink-0 ${
                  onlyRunningBots
                    ? 'bg-blue-600 text-white border-blue-600'
                    : 'bg-blue-50 dark:bg-blue-950/60 text-blue-600 dark:text-blue-400 border-blue-200/80 dark:border-blue-800 hover:bg-blue-100 dark:hover:bg-blue-900/60'
                }`}
              >
                <span className={`h-1.5 w-1.5 rounded-full animate-pulse ${onlyRunningBots ? 'bg-white' : 'bg-blue-500'}`} />
                <span>{runningBotsCount}</span>
              </button>
            )}
          </div>
          <button
            onClick={() => setIsCreateBotModalOpen(true)}
            className="flex items-center gap-1 px-2.5 py-1 rounded-lg bg-blue-600 text-white hover:bg-blue-500 text-[11px] font-medium transition-all shadow-xs cursor-pointer shrink-0"
            title="创建专属智能体"
          >
            <Plus className="h-3 w-3" />
            <span>新建</span>
          </button>
        </div>

        {/* 单行紧凑工具栏：搜索 + 动态分类下拉 */}
        <div className="px-2.5 py-2 border-b border-slate-100 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/40 flex items-center gap-1.5 shrink-0">
          <div className="relative flex-1 min-w-0 flex items-center">
            <Search className="absolute left-2.5 h-3.5 w-3.5 text-slate-400 pointer-events-none" />
            <input
              type="text"
              aria-label="搜索智能体"
              value={botSearchQuery}
              onChange={(e) => setBotSearchQuery(e.target.value)}
              placeholder="搜索智能体..."
              className="w-full h-7 pl-8 pr-6 text-[11px] rounded-lg border border-slate-200/80 dark:border-slate-700/80 bg-white dark:bg-slate-900 text-slate-800 dark:text-slate-200 placeholder-slate-400 focus:outline-hidden focus:ring-1 focus:ring-blue-500"
            />
            {botSearchQuery && (
              <button
                type="button"
                aria-label="清空智能体搜索"
                onClick={() => setBotSearchQuery('')}
                className="absolute right-1.5 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 p-0.5 cursor-pointer"
              >
                <X className="h-3 w-3" />
              </button>
            )}
          </div>

          <select
            aria-label="按分类筛选智能体"
            value={botFilter}
            disabled={isLoadingBots && bots.length === 0}
            onChange={(e) => setBotFilter(e.target.value)}
            title="按能力模式与业务域筛选智能体"
            className="h-7 max-w-[108px] shrink-0 rounded-lg border border-slate-200/80 dark:border-slate-700/80 bg-white dark:bg-slate-900 px-2 text-[11px] font-medium text-slate-700 dark:text-slate-200 focus:outline-hidden focus:ring-1 focus:ring-blue-500 cursor-pointer disabled:opacity-60"
          >
            {isLoadingBots && bots.length === 0 ? (
              <option value="all">全部</option>
            ) : (
              botFilterOptions.map((opt) => (
                <option key={opt.key} value={opt.key}>
                  {opt.label} ({opt.count})
                </option>
              ))
            )}
          </select>
        </div>

        {/* 智能体微信/WhatsApp风格列表 */}
        <div className="flex-1 overflow-y-auto p-2 space-y-1">
          {isLoadingBots && bots.length === 0 ? (
            <div className="space-y-2 py-1" aria-label="正在加载智能体列表">
              {[0, 1, 2].map((item) => (
                <div
                  key={item}
                  className="flex items-center gap-3 p-2.5 rounded-xl bg-slate-100/70 dark:bg-slate-800/40 animate-pulse"
                >
                  <div className="w-11 h-11 rounded-2xl bg-slate-200/80 dark:bg-slate-700/60 shrink-0" />
                  <div className="flex-1 space-y-2 min-w-0">
                    <div className="h-3 w-24 rounded bg-slate-200/80 dark:bg-slate-700/60" />
                    <div className="h-2.5 w-32 rounded bg-slate-200/60 dark:bg-slate-800" />
                  </div>
                </div>
              ))}
            </div>
          ) : filteredBots.length === 0 ? (
            <div className="py-8 px-3 text-center space-y-2">
              <p className="text-xs text-slate-400 dark:text-slate-500">
                {bots.length === 0 ? '暂无智能体，点击右上角「新建」创建' : '未找到匹配的智能体'}
              </p>
              {bots.length > 0 && (botFilter !== 'all' || onlyRunningBots || botSearchQuery.trim()) && (
                <button
                  type="button"
                  onClick={() => {
                    setBotFilter('all')
                    setOnlyRunningBots(false)
                    setBotSearchQuery('')
                  }}
                  className="text-[11px] font-medium text-blue-600 dark:text-blue-400 hover:underline cursor-pointer"
                >
                  重置筛选条件
                </button>
              )}
            </div>
          ) : (
            botSections.map((section) => (
              <div key={section.key} className="space-y-1">
                {section.title && (
                  <div className="px-2 pt-2 pb-0.5 flex items-center justify-between text-[10px] font-semibold text-slate-400 dark:text-slate-500 select-none">
                    <span>{section.title}</span>
                    <span className="font-mono">{section.bots.length}</span>
                  </div>
                )}
                {section.bots.map((bot) => {
                  const isActive = bot.id === activeBotId
                  const timeStr = formatChatTime(bot.last_message?.timestamp || bot.updated_at || bot.created_at)
                  const isDefault = Boolean(bot.is_default)
                  const activeRun = activeRunsMap[bot.id]
                  const isRunning = Boolean(activeRun && activeRun.status === 'running')
                  const streamStatus = activeRun?.stream_status || 'thinking'
                  const currentStep = activeRun?.current_step || 1
                  const runningLabel = streamStatus === 'waiting_approval'
                    ? '待确认'
                    : streamStatus === 'waiting_oauth'
                    ? '待授权'
                    : streamStatus === 'waiting_input'
                    ? '待选择'
                    : streamStatus === 'executing'
                    ? `执行中${currentStep > 1 ? ` #${currentStep}` : ''}`
                    : streamStatus === 'coding'
                    ? '编写中'
                    : streamStatus === 'answering'
                    ? '回复中'
                    : '思考中'
                  const runningDescription = streamStatus === 'waiting_approval'
                    ? '等待确认操作……'
                    : streamStatus === 'waiting_oauth'
                    ? '等待完成第三方授权……'
                    : streamStatus === 'waiting_input'
                    ? '等待你的选择……'
                    : streamStatus === 'executing'
                    ? '正在执行 Python / 工具代码……'
                    : streamStatus === 'coding'
                    ? '正在编写执行代码……'
                    : streamStatus === 'answering'
                    ? '正在组织并输出回答……'
                    : '正在分析问题……'
                  const category = classifyBotCategory(bot, availableServices)

                  return (
                    <button
                      key={bot.id}
                      onClick={() => {
                        setActiveBotId(bot.id)
                        if (isMobile) setIsMobileListOpen(false)
                      }}
                      className={`w-full text-left p-2.5 rounded-xl transition-all cursor-pointer flex items-center gap-3 border ${
                        isActive
                          ? 'bg-blue-50/90 dark:bg-blue-950/50 border-blue-200 dark:border-blue-800/80 shadow-xs'
                          : isRunning
                          ? 'bg-blue-50/40 dark:bg-blue-950/30 border-blue-200/60 dark:border-blue-800/50 text-slate-700 dark:text-slate-300 shadow-2xs hover:bg-blue-50/60 dark:hover:bg-blue-950/50'
                          : 'bg-transparent hover:bg-slate-100/80 dark:hover:bg-slate-800/50 border-transparent text-slate-700 dark:text-slate-300'
                      }`}
                    >
                      {/* 头像 */}
                      <div className="relative shrink-0">
                        <div
                          className={`w-11 h-11 rounded-2xl flex items-center justify-center text-xl shadow-2xs border transition-all ${
                            isActive
                              ? 'bg-blue-100 dark:bg-blue-900/60 border-blue-200 dark:border-blue-700 scale-102'
                              : 'bg-slate-100 dark:bg-slate-800 border-slate-200 dark:border-slate-700/80'
                          } ${
                            isRunning
                              ? 'ring-2 ring-blue-500/80 dark:ring-blue-400/90 shadow-sm shadow-blue-500/25'
                              : ''
                          }`}
                        >
                          {bot.avatar || '🤖'}
                        </div>
                        {/* 运行中呼吸光效水波纹指示灯 */}
                        {isRunning && (
                          <span className="absolute -top-1 -right-1 flex h-3 w-3 z-10" title="正在执行任务中">
                            <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-blue-400 opacity-75"></span>
                            <span className="relative inline-flex rounded-full h-3 w-3 bg-blue-500 border border-white dark:border-slate-900"></span>
                          </span>
                        )}
                        {isDefault && (
                          <span className="absolute -bottom-1 -right-1 px-1 py-0.2 rounded-full text-[8px] bg-amber-500 text-white font-bold shadow-2xs leading-none z-10">
                            内置
                          </span>
                        )}
                      </div>

                      {/* 会话信息与最新消息 */}
                      <div className="flex-1 min-w-0">
                        <div className="flex items-center justify-between gap-1 mb-1">
                          <div className="flex items-center gap-1.5 min-w-0 flex-1">
                            <span
                              className={`text-xs font-bold truncate ${
                                isActive ? 'text-blue-600 dark:text-blue-400' : 'text-slate-900 dark:text-slate-100'
                              }`}
                            >
                              {bot.name}
                            </span>
                            {category.kind === 'lightweight' ? (
                              <span className="px-1 py-0.2 rounded text-[8px] font-mono font-semibold bg-emerald-50 dark:bg-emerald-950/60 text-emerald-700 dark:text-emerald-300 border border-emerald-200 dark:border-emerald-800 shrink-0">
                                轻量
                              </span>
                            ) : category.kind === 'service' ? (
                              <span className={`px-1 py-0.2 rounded text-[8px] font-mono font-bold border shrink-0 ${getServiceBadgeClasses(category.badgeColor)}`}>
                                {category.tag || category.label}
                              </span>
                            ) : (
                              <span className="px-1 py-0.2 rounded text-[8px] font-mono font-semibold bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400 shrink-0">
                                通用
                              </span>
                            )}
                          </div>
                        {timeStr && (
                            <span className="text-[10px] text-slate-400 shrink-0 font-mono">
                              {timeStr}
                            </span>
                        )}
                      </div>

                      <p className="text-[11px] text-slate-500 dark:text-slate-400 leading-tight flex items-center gap-1 min-w-0">
                        {isRunning && (
                          <span className="inline-flex items-center gap-1 shrink-0 text-blue-600 dark:text-blue-400" role="status">
                            {streamStatus === 'waiting_approval'
                              ? <Shield className="w-2.5 h-2.5" />
                              : streamStatus === 'waiting_oauth'
                              ? <Lock className="w-2.5 h-2.5" />
                              : streamStatus === 'waiting_input'
                              ? <MessageCircleQuestion className="w-2.5 h-2.5" />
                              : <Loader2 className="w-2.5 h-2.5 animate-spin" />}
                            <span>[{runningLabel}]</span>
                          </span>
                        )}
                        <span className="truncate">
                          {isRunning ? (
                            <span className="text-blue-600 dark:text-blue-400">我：{runningDescription}</span>
                          ) : bot.last_message ? (
                            <>
                              <span className="text-slate-400 dark:text-slate-500">
                                {bot.last_message.role === 'user' ? '我: ' : ''}
                              </span>
                              <span>{bot.last_message.content || '...'}</span>
                            </>
                          ) : (
                            <span className="text-slate-400 dark:text-slate-500 italic">
                              {bot.description || '点击开始对话...'}
                            </span>
                          )}
                        </span>
                      </p>

                      {/* 资产统计微徽章 */}
                      {(bot.script_skills_count || bot.guidelines_count || bot.memories_count) ? (
                        <div className="flex items-center gap-2 mt-1 text-[9px] text-slate-400">
                          {bot.script_skills_count ? <span>⚡{bot.script_skills_count}</span> : null}
                          {bot.guidelines_count ? <span>🛡️{bot.guidelines_count}</span> : null}
                          {bot.memories_count ? <span>🧠{bot.memories_count}</span> : null}
                        </div>
                      ) : null}
                    </div>
                  </button>
                  )
                })}
              </div>
            ))
          )}
        </div>

        {/* 底部模型接入状态 */}
        <div className="p-3 border-t border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-900/60">
          <div className="flex items-center justify-between mb-1">
            <span className="text-[10px] font-semibold text-slate-400 uppercase tracking-wider">全局默认模型</span>
            {isAdminUser && (
            <button
              type="button"
              onClick={openModelSettings}
              title="前往系统配置 → 模型配置"
              className="text-[11px] text-blue-600 dark:text-blue-400 hover:underline flex items-center gap-0.5 cursor-pointer"
            >
              <Settings className="h-3 w-3" />
              <span>配置</span>
            </button>
            )}
          </div>
          <div className="flex items-center gap-2 text-xs font-mono text-slate-600 dark:text-slate-300">
            <span className={`h-2 w-2 rounded-full ${llmConfig.has_api_key ? 'bg-emerald-500' : 'bg-amber-500'}`} />
            <span className="truncate">{llmConfig.model_name || DEFAULT_MODEL_NAME}</span>
          </div>
        </div>
      </aside>

      {/* 2. 中间主区域：会话沙箱与代码执行 */}
      <section className="flex-1 min-w-0 flex flex-col h-full overflow-hidden bg-slate-50 dark:bg-slate-950 relative">
        {/* 会话顶部状态栏 */}
        <AgentChatHeader
          isMobile={isMobile}
          onOpenMobileList={() => setIsMobileListOpen(true)}
          isLoadingBots={isLoadingBots}
          activeBot={activeBot}
          activeBotId={activeBotId}
          availableServices={availableServices}
          isSwitchingScope={isSwitchingScope}
          showModeMenu={showModeMenu}
          setShowModeMenu={setShowModeMenu}
          modeMenuRef={modeMenuRef}
          onQuickSwitchServiceScope={handleQuickSwitchServiceScope}
          chatWidthMode={chatWidthMode}
          onToggleChatWidth={() => setChatWidthMode((prev) => (prev === 'wide' ? 'standard' : 'wide'))}
          isStartingNewTopic={isStartingNewTopic}
          isClearingHistory={isClearingHistory}
          onNewTopic={handleNewTopic}
          onRequestClearHistory={() => setShowClearHistoryConfirm(true)}
          isDrawerOpen={isDrawerOpen}
          onToggleDrawer={() => setIsDrawerOpen(!isDrawerOpen)}
          showMoreMenu={showMoreMenu}
          setShowMoreMenu={setShowMoreMenu}
          moreMenuRef={moreMenuRef}
          isExporting={isExporting}
          isLightweightMode={isLightweightMode}
          showBrowserButton={!isLightweightMode && Boolean(activeBotId) && browserCapabilityAvailable}
          hasActiveLiveBrowser={browserSessionActive}
          liveBrowserTakeover={browserTakeoverActive}
          browserDrawerOpen={browserDrawerOpen}
          isLocalBrowser={isLocalDrawerMode}
          startingLiveBrowser={startingLiveBrowser}
          onOpenOrStartBrowser={handleToggleOrStartLiveBrowser}
          showTerminalButton={!isLightweightMode && Boolean(activeBotId)}
          terminalOpen={terminalOpen}
          terminalConnected={terminalConnected}
          onToggleTerminal={() => setTerminalOpen((prev) => !prev)}
          onOpenExtensions={() => {
            setActiveTab('extensions')
            setIsDrawerOpen(true)
          }}
          onOpenTopology={() => setShowTopologyModal(true)}
          onOpenSubagents={() => setShowSubagentsDialog(true)}
          onOpenApprovalHistory={() => {
            setShowApprovalHistory(true)
            void fetchApprovalHistory(activeBotId, botRequestEpochRef.current)
          }}
          onOpenHistorySearch={() => setShowHistorySearchDialog(true)}
          onOpenWorkspace={() => {
            setBranchSnapshotInitialTab('workspace')
            setShowBranchSnapshotDialog(true)
          }}
          onOpenBranchesAndSnapshots={() => {
            setBranchSnapshotInitialTab('branches')
            setShowBranchSnapshotDialog(true)
          }}
          onOpenAutomations={() => setShowAutomationsDialog(true)}
          onExportChat={handleExportChat}
          onPreviewHtml={handlePreviewHtml}
        />

        {/* 聊天气泡列表 */}
        <div className="relative flex-1 min-h-0 flex flex-col">
        <ChatQuestionOutline
          messages={messages}
          scrollContainerRef={messagesContainerRef}
          hasMoreHistory={hasMoreHistory}
          isLoadingMoreHistory={isLoadingMoreHistory}
          onLoadEarlierHistory={loadEarlierHistory}
          onScrollToBottom={() => scrollToBottom()}
        />
        <div
          ref={messagesContainerRef}
          onScroll={handleScroll}
          onWheel={handleWheel}
          className="flex-1 overflow-y-auto overflow-x-hidden px-2.5 sm:px-4 py-4 sm:py-5 relative min-w-0"
          style={{ overflowAnchor: 'auto' }}
        >
          <div ref={messagesContentRef} className={messages.length === 0 ? 'h-full' : 'space-y-6'}>
          {messages.length === 0 ? (
            isChatHydrating ? (
              <div className="h-full flex flex-col items-center justify-center text-center p-6 max-w-md mx-auto">
                <Loader2 className="h-7 w-7 text-blue-500 animate-spin mb-3" />
                <p className="text-xs font-medium text-slate-500 dark:text-slate-400">正在加载当前智能体会话...</p>
              </div>
            ) : historyLoadError ? (
              <div className="h-full flex flex-col items-center justify-center text-center p-6 max-w-md mx-auto space-y-3">
                <p className="text-xs text-rose-500 font-medium">{historyLoadError}</p>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => activeBotId && void loadBotHistory(activeBotId, botRequestEpochRef.current)}
                  className="text-xs cursor-pointer"
                >
                  <RefreshCw className="h-3.5 w-3.5 mr-1.5" />
                  <span>重试加载</span>
                </Button>
              </div>
            ) : (
            <div className="h-full flex flex-col items-center justify-center text-center p-6 max-w-xl mx-auto">
              {(() => {
                const hasReadyCatalogModel =
                  Boolean(availableModelCatalog.models && availableModelCatalog.models.length > 0) ||
                  availableModelCatalog.profiles.some(
                    (p) => Boolean(p.has_api_key) || String(p.provider || '').toLowerCase() === 'ollama'
                  )
                const showQuickstart =
                  availableModelsLoaded && !hasReadyCatalogModel && !quickstartDismissed
                if (!showQuickstart) return null
                return (
                  <div className="mb-6 w-full rounded-2xl border border-blue-200 bg-blue-50/60 p-4 text-left shadow-xs dark:border-blue-900/70 dark:bg-blue-950/30">
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <h4 className="text-xs font-bold text-slate-900 dark:text-slate-100">
                          3 步快速开始
                        </h4>
                        <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                          {isAdminUser
                            ? '首次使用只需填好模型密钥，就能立即开始对话与调用工具。'
                            : '当前尚未检测到可用大模型，请联系管理员完成配置后即可开始对话。'}
                        </p>
                      </div>
                      <button
                        type="button"
                        onClick={() => {
                          setQuickstartDismissed(true)
                          try { localStorage.setItem('nova_quickstart_dismissed', '1') } catch { /* ignore */ }
                          showToast({
                            type: 'info',
                            message: isAdminUser
                              ? '已收起快速开始卡片，可随时在左下角点击「配置」设置模型'
                              : '已收起快速开始卡片',
                          })
                        }}
                        className="rounded px-1.5 py-0.5 text-[11px] text-slate-400 hover:bg-white/70 hover:text-slate-600 dark:hover:bg-slate-800 cursor-pointer"
                      >
                        暂不提示
                      </button>
                    </div>
                    <ol className="mt-3 space-y-2 text-xs">
                      <li className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-white/90 px-3 py-2 dark:bg-slate-900/70">
                        <span className="font-medium text-slate-800 dark:text-slate-100">
                          {isAdminUser
                            ? '1. 配置一个大模型密钥（DeepSeek / OpenAI / 本地 Ollama）'
                            : '1. 联系管理员完成大模型密钥配置'}
                        </span>
                        {isAdminUser && (
                          <button
                            type="button"
                            onClick={openModelSettings}
                            className="shrink-0 rounded-lg bg-blue-600 px-2.5 py-1 text-[11px] font-medium text-white hover:bg-blue-500 cursor-pointer"
                          >
                            去配置 →
                          </button>
                        )}
                      </li>
                      <li className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-white/70 px-3 py-2 dark:bg-slate-900/50">
                        <span className="text-slate-600 dark:text-slate-300">
                          2. 按需接入业务 API 或 MCP 工具（可选）
                        </span>
                        <div className="flex items-center gap-1.5">
                          {isAdminUser && (
                            <button
                              type="button"
                              onClick={openServiceSettings}
                              className="rounded-lg border border-slate-200 bg-white px-2 py-0.5 text-[11px] text-slate-600 hover:border-blue-400 hover:text-blue-600 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300 cursor-pointer"
                            >
                              接服务
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={() => onNavigateToExtensions?.({ tab: 'mcp' })}
                            className="rounded-lg border border-slate-200 bg-white px-2 py-0.5 text-[11px] text-slate-600 hover:border-blue-400 hover:text-blue-600 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300 cursor-pointer"
                          >
                            接 MCP
                          </button>
                        </div>
                      </li>
                      <li className="rounded-xl bg-white/60 px-3 py-2 text-slate-500 dark:bg-slate-900/40 dark:text-slate-400">
                        3. 在下方输入你的问题，或直接点一条推荐指令开始
                      </li>
                    </ol>
                  </div>
                )
              })()}
              <div className="h-16 w-16 rounded-2xl bg-gradient-to-tr from-blue-600 to-indigo-600 text-white flex items-center justify-center shadow-lg shadow-blue-500/20 mb-4">
                <Bot className="h-8 w-8" />
              </div>
              <h3 className="text-base font-bold text-slate-800 dark:text-slate-100 mb-1">
                你好，我是 {activeBot?.name || '智能助手'}
              </h3>
              <p className="text-xs text-slate-500 dark:text-slate-400 mb-6 leading-relaxed">
                {isLightweightMode
                  ? '轻量对话模式：适合日常问答、查资料与记住你的偏好，可随时在顶部切换模式。'
                  : '可以直接帮你查资料、调用已接入的服务与工具、分析文件或自动整理任务结果。'}
              </p>

              {/* 快捷指令引导 */}
              <div className="w-full text-left">
                <div className="flex items-center justify-between mb-2 select-none">
                  <span className="text-[11px] font-semibold text-slate-500 dark:text-slate-400 uppercase tracking-wider flex items-center gap-1.5">
                    <Sparkles className="h-3.5 w-3.5 text-amber-500" />
                    <span>针对「{activeBot?.name || '当前智能体'}」的人格推荐指令：</span>
                  </span>
                  <button
                    onClick={handleRefreshSuggestedPrompts}
                    disabled={isRefreshingPrompts || !activeBot?.permissions?.can_edit_definition}
                    className="text-[11px] text-blue-600 dark:text-blue-400 hover:text-blue-700 dark:hover:text-blue-300 flex items-center gap-1 cursor-pointer font-medium disabled:opacity-40 transition-colors"
                    title="点击根据当前智能体人设，通过大模型换一批推荐指令"
                  >
                    <RefreshCw className={`h-3 w-3 ${isRefreshingPrompts ? 'animate-spin' : ''}`} />
                    <span>换一换</span>
                  </button>
                </div>
                <div className="grid grid-cols-1 gap-2">
                  {(activeBot?.suggested_prompts && activeBot.suggested_prompts.length > 0
                    ? activeBot.suggested_prompts
                    : isLightweightMode
                    ? [
                        `结合你的人设定位，为我梳理【${activeBot?.name || '当前智能体'}】适合处理哪些日常工作？`,
                        '检索已挂载的知识库文档，为我总结其中的核心规范与注意事项',
                        '把我常用的输出格式和沟通偏好记录到你的长期记忆中',
                        '帮我把下面一段零散记录整理成结构化的周报/待办清单',
                      ]
                    : [
                        `结合已授权的 ${totalApisCount} 项业务接口，为我梳理【${activeBot?.name || '当前智能体'}】的核心能力清单`,
                        '编写 Python 脚本批量查询关键业务状态并汇总关键指标',
                        '读取上传的数据表格或日志文档，定位异常条目并生成分析结论',
                        '将我常用的排查参数与查询条件记录在你的长期记忆中',
                      ]
                  ).map((prompt: string, idx: number) => (
                    <button
                      key={idx}
                      onClick={() => handleSendMessage(prompt)}
                      className="p-2.5 text-xs text-left rounded-xl bg-white dark:bg-slate-900 border border-slate-200/80 dark:border-slate-800 hover:border-blue-400 dark:hover:border-blue-600 text-slate-700 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400 transition-all shadow-2xs cursor-pointer flex items-center justify-between group"
                    >
                      <span className="truncate">{prompt}</span>
                      <ArrowRight className="h-3 w-3 opacity-0 group-hover:opacity-100 transition-opacity text-blue-500 shrink-0 ml-2" />
                    </button>
                  ))}
                </div>
              </div>
            </div>
            )
          ) : (
            <>
              {/* 顶部会话历史起点与向上翻页加载状态 */}
              {hasMoreHistory ? (
                <div className="flex items-center justify-center py-2 text-[11px] text-slate-400 select-none">
                  {isLoadingMoreHistory ? (
                    <div className="flex items-center gap-1.5 px-3 py-1 rounded-full bg-slate-100 dark:bg-slate-800 text-blue-600 dark:text-blue-400">
                      <Sparkles className="h-3.5 w-3.5 animate-spin" />
                      <span>正在加载更早历史会话...</span>
                    </div>
                  ) : (
                    <button
                      onClick={loadEarlierHistory}
                      className="flex items-center gap-1 px-3 py-1 rounded-full bg-slate-100 hover:bg-slate-200 dark:bg-slate-800 dark:hover:bg-slate-700 text-slate-500 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200 transition-colors cursor-pointer text-[11px]"
                    >
                      <ArrowDown className="h-3 w-3 rotate-180" />
                      <span>向上滑动或点击加载更早历史</span>
                    </button>
                  )}
                </div>
              ) : (
                <div className="flex items-center justify-center gap-2 py-2 text-[11px] text-slate-400/60 select-none">
                  <div className="h-px bg-slate-200 dark:bg-slate-800/80 w-12" />
                  <span>已展示全部历史会话（共 {totalHistoryCount || messages.length} 条记录）</span>
                  <div className="h-px bg-slate-200 dark:bg-slate-800/80 w-12" />
                </div>
              )}

              <AgentChatMessages
                key={activeBotId}
                messages={messages}
                bots={bots}
                activeBotId={activeBotId}
                activeRun={activeRunsMap[activeBotId]}
                modelName={activeBot?.model_override?.model_name || llmConfig.model_name}
                containerWidthClass={chatContainerWidthClass}
                lastAssistantMessageId={lastAssistantMessageId}
                isBotBusy={isBotBusy}
                isStopping={isStopping}
                isClearingHistory={isClearingHistory}
                isResolvingApproval={isResolvingApproval}
                submittingQuestionId={submittingQuestionId}
                submittingSecureFormId={submittingSecureFormId}
                copiedCodeId={copiedCodeId}
                copyToClipboard={copyToClipboard}
                canDistillSkill={!isLightweightMode}
                distillingMessageId={distillingMessageId}
                onDistillSkill={(msg) => void handleDistillSkill(msg)}
                distillingExperienceMessageId={distillingExperienceMessageId}
                onDistillExperience={(msg) => void handleDistillExperience(msg)}
                capturingEvalMessageId={capturingEvalMessageId}
                onCaptureEvalCase={(msg) => void handleCaptureEvalCase(msg)}
                getAttachmentIcon={getAttachmentIcon}
                setPreviewImage={setPreviewImage}
                onPreviewArtifact={setPreviewArtifact}
                onOpenCitationDoc={(citation: CitationItem) => {
                  if (!citation.doc_id) return
                  if (citation.kb_scope === 'shared' && citation.kb_id) {
                    setCitationDrawerTarget({
                      kbId: citation.kb_id,
                      docId: citation.doc_id,
                      chunkIndex: typeof citation.chunk_index === 'number' ? citation.chunk_index : null,
                    })
                    return
                  }
                  if (!activeBotId) return
                  setCitationDrawerTarget({
                    kbId: activeBotId,
                    docId: citation.doc_id,
                    apiBase: `/api/agent/bots/${encodeURIComponent(activeBotId)}/knowledge`,
                    chunkIndex: typeof citation.chunk_index === 'number' ? citation.chunk_index : null,
                  })
                }}
                onOpenLiveDesktop={(sid) => {
                  setLiveBrowserSessionId(sid)
                  setBrowserViewMode('expanded')
                }}
                activeLiveSessionId={activeLiveBrowser?.session_id || ''}
                onEditAndResend={handleInlineEditResend}
                onOpenRewindTimeline={(msg) => {
                  setRewindDialogInitial({
                    messageId: msg.metadata?.persisted_message_id || msg.id,
                    restoreWorkspace: false,
                  })
                  setShowRewindDialog(true)
                }}
                onInlineEditStateChange={setIsInlineEditingMessage}
                onRewindToMessage={(msg) =>
                  void handleRewindSession({
                    messageId: msg.metadata?.persisted_message_id || msg.id,
                    uiMessageId: msg.id,
                    fallbackPrompt: msg.content,
                  })
                }
                onDeleteTurn={(msg) => void handleDeleteTurn(msg)}
                rewindingMessageId={rewindingMessageId}
                handleRegenerate={handleRegenerate}
                resumableCheckpoint={resumableCheckpoint}
                onResumeCheckpoint={(ckpt, msgId) => void handleResumeCheckpoint(ckpt, msgId)}
                onForkFromMessage={(msg) => void handleForkFromMessage(msg)}
                forkingMessageId={forkingMessageId}
                handleExportAllFiles={handleExportAllFiles}
                onOpenExtensions={(connectionId) =>
                  onNavigateToExtensions
                    ? onNavigateToExtensions({ tab: 'mcp', assetId: connectionId || undefined })
                    : setExtensionDialog({ connectionId })
                }
                onSelectBot={(botId) => {
                  if (botId && botId !== activeBotId) setActiveBotId(botId)
                }}
                handleApprovalDecision={handleApprovalDecision}
                handleQuestionResponse={handleQuestionResponse}
                handleSecureFormSubmit={handleSecureFormSubmit}
                handleSendMessage={handleSendMessage}
              />
            </>
          )}
          {activeBotId && activeRunsMap[activeBotId]?.status === 'running' && <McpInputInbox key={activeBotId} botId={activeBotId} runId={activeRunsMap[activeBotId]?.run_id} />}
          {durableApprovals
            .filter(
              (item) =>
                (!item.decision || item.decision === 'suspended')
                && !messages.some((msg) => msg.pendingApproval?.approval_id === item.approval_id),
            )
            .map((item) => (
              <div key={item.approval_id} className={`${chatContainerWidthClass} mx-auto px-2 sm:px-4`}>
                <ConsentGateCard
                  approval={item}
                  activeBotId={activeBotId}
                  onOpenLiveDesktop={(sid) => {
                    setLiveBrowserSessionId(sid)
                    setBrowserViewMode('expanded')
                  }}
                  onDecide={(decision, options) => handleApprovalDecision(item.approval_id, decision, options)}
                  isResolving={isStopping || isClearingHistory || isResolvingApproval === item.approval_id}
                />
              </div>
            ))}
          {pendingSecureForms
            .filter(
              (item) =>
                item.status === 'pending'
                && !messages.some((msg) => msg.secureFormCards?.some((card) => card.form_id === item.form_id)),
            )
            .map((item) => (
              <div key={item.form_id} className={`${chatContainerWidthClass} mx-auto px-2 sm:px-4`}>
                <AgentSecureFormCard
                  form={item}
                  onSubmit={(values) => handleSecureFormSubmit(item, 'submit', values)}
                  onCancel={() => handleSecureFormSubmit(item, 'cancel')}
                  isSubmitting={isStopping || isClearingHistory || submittingSecureFormId === item.form_id}
                />
              </div>
            ))}
          <div ref={messagesEndRef} />
          </div>

          {/* 浮动“直达最新”气泡：瞬时直达底部，移除迟缓的滚动动画 */}
          {showScrollBottom && (
            <button
              onClick={() => scrollToBottom()}
              className="sticky bottom-2 left-1/2 -translate-x-1/2 z-20 flex items-center gap-1.5 px-3.5 py-1.5 rounded-full bg-blue-600 hover:bg-blue-500 text-white text-xs font-semibold shadow-lg hover:shadow-xl transition-all cursor-pointer animate-in fade-in slide-in-from-bottom-2 duration-150"
            >
              <ArrowDown className="h-3.5 w-3.5" />
              <span>发现新内容，点击直达最新</span>
            </button>
          )}
        </div>
        </div>

        {/* 仅在「弹窗收起 + AI 正在等待人工交还操控」时展示极轻提醒，平时不再常驻占位置 */}
        {activeLiveBrowser && browserViewMode === 'minimized' && isGenerating && activeLiveBrowser.takeover_active && (
          <div className="px-4 pt-1 shrink-0 relative z-10">
            <div className={`${chatContainerWidthClass} mx-auto px-2 sm:px-4`}>
              <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5 rounded-xl border border-amber-200/80 dark:border-amber-800/70 bg-amber-50/90 dark:bg-amber-950/50 text-xs shadow-2xs">
                <div className="flex items-center gap-2 min-w-0 flex-1">
                  <span className="h-2 w-2 rounded-full bg-amber-500 animate-pulse shrink-0" />
                  <Globe className="h-3.5 w-3.5 text-amber-600 dark:text-amber-400 shrink-0" />
                  <span className="font-medium text-amber-900 dark:text-amber-200 truncate">
                    AI 等待你完成浏览器操作并交还操控
                  </span>
                </div>
                <div className="flex items-center gap-1.5 shrink-0">
                  <button
                    type="button"
                    onClick={() => {
                      setLiveBrowserSessionId(activeLiveBrowser.session_id)
                      setBrowserViewMode(lastOpenBrowserMode)
                    }}
                    className="px-2 py-0.5 rounded-lg border border-amber-300 dark:border-amber-700 bg-white/80 dark:bg-slate-900/70 text-amber-800 dark:text-amber-200 hover:bg-amber-100/80 dark:hover:bg-amber-900/50 text-[11px] font-medium cursor-pointer transition-colors"
                  >
                    打开浏览器
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      const sid = activeLiveBrowser.session_id
                      const token = getAccessToken()
                      void fetch(
                        `/api/agent/bots/${encodeURIComponent(activeBotId)}/browser/live/${encodeURIComponent(sid)}/takeover`,
                        {
                          method: 'POST',
                          headers: {
                            'Content-Type': 'application/json',
                            ...(token ? { Authorization: `Bearer ${token}` } : {}),
                          },
                          body: JSON.stringify({ active: false }),
                        },
                      ).then((res) => {
                        if (res.ok) {
                          syncLiveBrowserStatus({ takeover_active: false })
                        } else {
                          showToast({ type: 'error', message: '交还浏览器操控失败，请打开窗口重试' })
                        }
                      }).catch(() => {
                        showToast({ type: 'error', message: '交还浏览器操控失败，请打开窗口重试' })
                      })
                    }}
                    className="px-2 py-0.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-white text-[11px] font-medium cursor-pointer transition-colors"
                  >
                    交还 AI
                  </button>
                </div>
              </div>
            </div>
          </div>
        )}

        <ProactiveSuggestionsBanner
          suggestions={proactiveSuggestions}
          busySuggestionId={busySuggestionId}
          chatContainerWidthClass={chatContainerWidthClass}
          onAccept={handleAcceptSuggestion}
          onDismiss={handleDismissSuggestion}
        />

        <EvolutionProposalBanner
          proposals={evolutionProposals}
          busyProposalId={busyProposalId}
          chatContainerWidthClass={chatContainerWidthClass}
          onAccept={handleAcceptEvolutionProposal}
          onDismiss={handleDismissEvolutionProposal}
        />

        {/* 底部输入框：去除通栏白色底框与生硬顶边框，改用悬浮自适应现代聊天卡片 */}
        <AgentChatComposer
          chatContainerWidthClass={chatContainerWidthClass}
          isSlashMenuOpen={isSlashMenuOpen}
          pendingQuestion={pendingQuestion}
          isGenerating={isGenerating}
          slashQuery={slashQuery}
          filteredSlashCommands={filteredSlashCommands}
          selectedSlashIndex={selectedSlashIndex}
          slashCommandsLoading={slashCommandsLoading}
          slashCommandsError={slashCommandsError}
          onSelectSlashCommand={handleSelectSlashCommand}
          onHoverSlashIndex={setSelectedSlashIndex}
          activeSlashCommand={activeSlashCommand}
          slashArguments={slashArguments}
          onChangeSlashArgument={(commandId, name, value) =>
            setSlashArguments((previous) => ({
              ...previous,
              [commandId]: { ...previous[commandId], [name]: value },
            }))
          }
          onRemoveSlashCommand={() => {
            setInputMessage((value) => value.replace(/^\s*\S+\s*/, ''))
            setIsSlashMenuOpen(false)
          }}
          isMentionDropdownOpen={isMentionDropdownOpen}
          filteredMentionBots={filteredMentionBots}
          filteredMentionKbs={filteredMentionKbs}
          filteredMentionExtensions={filteredMentionExtensions}
          pinnedExtensions={pinnedExtensions}
          mentionDropdownRef={mentionDropdownRef}
          selectedMentionIndex={selectedMentionIndex}
          onSelectMentionBot={handleSelectMentionBot}
          onSelectMentionKb={handleSelectMentionKb}
          onSelectMentionExtension={handleSelectMentionExtension}
          onRemovePinnedExtension={handleRemovePinnedExtension}
          onHoverMentionIndex={setSelectedMentionIndex}
          sessionSharedKbs={sessionSharedKbs}
          activeSessionSharedKbs={activeSessionSharedKbs}
          enabledPrivateDocsCount={enabledPrivateDocsCount}
          includePrivateKb={sessionKbOverride.includePrivateKb}
          hasKnowledgeOverride={hasKnowledgeOverride}
          isKnowledgePopoverOpen={isKnowledgePopoverOpen}
          setIsKnowledgePopoverOpen={setIsKnowledgePopoverOpen}
          composerKnowledgeRef={composerKnowledgeRef}
          onToggleSessionSharedKb={handleToggleSessionSharedKb}
          onTogglePrivateKb={handleTogglePrivateKb}
          onResetSessionKnowledge={handleResetSessionKnowledge}
          onClearSessionKnowledge={handleClearSessionKnowledge}
          attachedFiles={attachedFiles}
          isUploadingFile={isUploadingFile}
          getAttachmentIcon={getAttachmentIcon}
          onPreviewImage={(img) => setPreviewImage(img)}
          onRemoveAttachment={(idx) => {
            revokeLocalPreviewUrl(attachedFiles[idx]?.data_url)
            setAttachedFiles((prev) => prev.filter((_, i) => i !== idx))
          }}
          activeQueuedSteers={activeQueuedSteers}
          activeQueuedFollowUps={activeQueuedFollowUps}
          isDraggingOver={isDraggingOver}
          onDragOver={handleDragOver}
          onDragLeave={handleDragLeave}
          onDrop={handleDrop}
          textareaRef={textareaRef}
          fileInputRef={fileInputRef}
          inputMessage={inputMessage}
          onInputChange={handleInputChange}
          onInputKeyDown={handleInputKeyDown}
          onPaste={handlePaste}
          onFileInputChange={handleFileInputChange}
          isBotBusy={isBotBusy}
          isStopping={isStopping}
          isClearingHistory={isClearingHistory}
          isLightweightMode={isLightweightMode}
          isDelegationEnabled={isDelegationEnabled}
          activeBot={activeBot}
          totalApisCount={totalApisCount}
          onStartMention={handleStartMention}
          composerModelRef={composerModelRef}
          composerReasoningRef={composerReasoningRef}
          isModelPopoverOpen={isModelPopoverOpen}
          setIsModelPopoverOpen={setIsModelPopoverOpen}
          isReasoningPopoverOpen={isReasoningPopoverOpen}
          setIsReasoningPopoverOpen={setIsReasoningPopoverOpen}
          effectiveBotProvider={effectiveBotProvider}
          effectiveBotModelName={effectiveBotModelName}
          effectiveBotReasoning={effectiveBotReasoning}
          sessionModelId={activeSessionModel?.model_id || ''}
          sessionReasoningEffort={activeSessionReasoning}
          assistantDefaultModelLabel={assistantDefaultModelLabel}
          assistantDefaultReasoningLabel={REASONING_SHORT_LABELS[assistantDefaultReasoning] || assistantDefaultReasoning}
          reasoningShortLabels={REASONING_SHORT_LABELS}
          hasExplicitModelOverride={hasExplicitModelOverride}
          hasExplicitReasoningOverride={hasExplicitReasoningOverride}
          canQuickEditModel={canQuickEditModel}
          availableModelCatalog={availableModelCatalog}
          llmConfig={llmConfig}
          onQuickUpdateModelOverride={handleQuickUpdateModelOverride}
          isAdminUser={isAdminUser}
          onOpenModelSettings={openModelSettings}
          isReadOnlyMode={effectiveReadOnlyMode}
          readOnlyLockedByServer={readOnlyLockedByServer}
          readOnlyLockReason={readOnlyLockState?.reason || ''}
          onToggleReadOnlyMode={() => void handleToggleReadOnlyMode()}
          showBrowserQuickButton={!isLightweightMode && Boolean(activeBotId)}
          browserEnabled={browserCapabilityAvailable}
          hasActiveLiveBrowser={browserSessionActive}
          liveBrowserTakeover={browserTakeoverActive}
          browserDrawerOpen={browserDrawerOpen}
          isLocalBrowser={isLocalDrawerMode}
          startingLiveBrowser={startingLiveBrowser}
          onToggleOrStartBrowser={handleToggleOrStartLiveBrowser}
          onOpenBrowserSettings={openSandboxSettings}
          submittingQuestionId={submittingQuestionId}
          onSubmit={handleComposerSubmit}
          onSteerSubmit={() => {
            const text = inputMessage
            const botId = activeBotId
            const epoch = botRequestEpochRef.current
            void handleSteerRun(text, 'steer').then((ok) => {
              if (ok && isCurrentBotRequest(botId, epoch)) {
                setInputMessage((current) => (current === text ? '' : current))
              }
            })
          }}
          onFollowUpSubmit={() => {
            const text = inputMessage
            const botId = activeBotId
            const epoch = botRequestEpochRef.current
            void handleSteerRun(text, 'follow_up').then((ok) => {
              if (ok && isCurrentBotRequest(botId, epoch)) {
                setInputMessage((current) => (current === text ? '' : current))
              }
            })
          }}
          onStopGeneration={handleStopGeneration}
        />
      </section>

      <BrowserLiveDrawer
        open={
          Boolean(activeBotId)
          && browserViewMode !== 'minimized'
          && (isLocalDrawerMode || Boolean(liveBrowserSessionId))
        }
        mode={browserViewMode === 'expanded' ? 'expanded' : 'pip'}
        onModeChange={(nextMode) => {
          setBrowserViewMode(nextMode)
        }}
        botId={activeBotId}
        sessionId={isLocalDrawerMode ? (localTaskStatus?.session_id || '') : (liveBrowserSessionId || '')}
        backend={activeDrawerBackend}
        localConnected={localBrowserInfo.connected}
        localTask={localTaskStatus}
        onLocalTaskSync={syncLocalTaskStatus}
        onOpenBrowserSettings={openSandboxSettings}
        canSwitchBackend={localBrowserInfo.connected && sandboxBrowserEnabled}
        onSwitchBackend={(next) => {
          setSessionBrowserBackendOverride(next)
          setBrowserViewMode('pip')
        }}
        isGenerating={isGenerating}
        onStatusSync={syncLiveBrowserStatus}
        onClose={() => setBrowserViewMode('minimized')}
        onSessionClosed={() => {
          if (isLocalDrawerMode) {
            syncLocalTaskStatus?.(null)
            setBrowserViewMode('minimized')
            resetLastOpenBrowserMode?.()
          } else {
            setActiveLiveBrowser(null)
            setLiveBrowserSessionId(null)
            setBrowserViewMode('minimized')
            resetLastOpenBrowserMode?.()
          }
        }}
      />

      <SandboxTerminalDrawer
        open={terminalOpen && Boolean(activeBotId) && !isLightweightMode}
        expanded={terminalExpanded}
        onExpandedChange={setTerminalExpanded}
        onClose={() => setTerminalOpen(false)}
        botId={activeBotId}
        readOnly={effectiveReadOnlyMode}
        onConnectionChange={setTerminalConnected}
        onWorkspaceSynced={() => {
          if (activeBotId) {
            void fetchBotFiles(activeBotId)
          }
        }}
        showToast={showToast}
      />

      <AgentAssetDrawer
        isDrawerOpen={isDrawerOpen}
        onClose={() => setIsDrawerOpen(false)}
        windowWidth={windowWidth}
        activeTab={activeTab}
        onSelectTab={(tab) => {
          setActiveTab(tab)
          if (tab === 'files') void fetchBotFiles()
          if (tab === 'knowledge') void fetchKnowledgeDocs()
        }}
        activeBotId={activeBotId}
        activeBot={activeBot}
        isAdminUser={isAdminUser}
        currentIdentity={currentIdentity}
        ownershipSubject={ownershipSubject}
        setOwnershipSubject={setOwnershipSubject}
        handleTransferOwnership={handleTransferOwnership}
        prompt={{
          activeBot,
          llmConfig,
          availableModelCatalog,
          isAdminUser,
          botFilesCount: botFiles.length,
          onSaveBasePrompt: handleSaveBasePrompt,
          onSaveBotConfig: handleSaveBotConfig,
          isSavingBasePrompt,
          onOpenEditProfileModal: handleOpenEditProfileModal,
          onOpenModelModal: openModelSettings,
          onOpenSecuritySettings: openSecuritySettings,
          onOpenAutomations: () => setShowAutomationsDialog(true),
          onOpenHistorySearch: () => setShowHistorySearchDialog(true),
          onOpenTopology: () => setShowTopologyModal(true),
          onOpenApprovalHistory: () => {
            setShowApprovalHistory(true)
            void fetchApprovalHistory(activeBotId, botRequestEpochRef.current)
          },
          onDeleteActiveBot: handleDeleteActiveBot,
          onDeleteGuideline: (gId) => setDeletingGuidelineId(gId),
          onDeleteMemory: (key) => setDeletingMemoryKey(key),
          onInspectSkill: (skill) => {
            setInspectingSkill(skill)
            setIsSkillModalOpen(true)
          },
          patrolConfig,
          isRunningPatrol,
          onSavePatrolConfig: handleSavePatrolConfig,
          onRunPatrolNow: handleRunPatrolNow,
          showToast,
        }}
        extensions={{
          botId: activeBotId,
          refreshKey: packagesRefresh,
          onOpenManager: (opts) => {
            setExtensionDialog(opts || {})
          },
          onOpenExtensionsCenter: onNavigateToExtensions,
          onBindingsChanged: () => setPackagesRefresh((v) => v + 1),
          showToast,
        }}
        skills={{
          scriptSkills: activeBot?.script_skills || [],
          isPublicBot: activeBot?.visibility === 'public',
          onInspectScriptSkill: (skill) => {
            setInspectingSkill(skill)
            setIsSkillModalOpen(true)
          },
          onDeleteScriptSkill: setDeletingScriptSkill,
          botId: activeBotId,
          refreshKey: packagesRefresh,
          onOpenPackages: (packageId) =>
            onNavigateToExtensions
              ? onNavigateToExtensions({ tab: 'skill_package', assetId: packageId })
              : setExtensionDialog({ tab: 'skill_package', packageId }),
          onEditScriptSkill: (skill) => {
            setSkillDraftPayload(null)
            setEditingScriptSkill(skill)
            setIsSaveSkillModalOpen(true)
          },
          onPackageDraft: (skill) => void generatePackageDraft(skill),
          onCreateScriptSkill: () => {
            setSkillDraftPayload(null)
            setEditingScriptSkill(null)
            setIsSaveSkillModalOpen(true)
          },
          onRunScriptSkill: (name) => handleSendMessage(`请运行脚本技能 ${name}`),
        }}
        files={{
          botFiles,
          isLoadingFiles,
          isCleaningFiles,
          onCleanupOrphanFiles: handleCleanupOrphanFiles,
          onExportAllFiles: handleExportAllFiles,
          onDeleteBotFile: handleDeleteBotFile,
          onBatchDeleteBotFiles: handleBatchDeleteBotFiles,
          onRefreshFiles: () => void fetchBotFiles(activeBotId),
          onPreviewImage: setPreviewImage,
          onPreviewArtifact: setPreviewArtifact,
          getAttachmentIcon,
        }}
        knowledge={{
          activeBotId,
          isPublicBot: activeBot?.visibility === 'public',
          knowledgeDocs,
          isLoadingKnowledge,
          isReindexingKnowledge,
          isReparsingKnowledge,
          activeReparseJob,
          isSearchingKnowledge,
          knowledgeSearchQuery,
          setKnowledgeSearchQuery,
          knowledgeSearchResults,
          knowledgeSearchWarnings,
          knowledgeRetrievalStatus,
          knowledgeRetrievalSettings,
          isSavingRetrievalSettings,
          hasSearchedKnowledge,
          onToggleKnowledgeDoc: handleToggleKnowledgeDoc,
          onDeleteKnowledgeDoc: handleDeleteKnowledgeDoc,
          onRetryKnowledgeDoc: handleRetryKnowledgeDoc,
          onBatchDeleteKnowledgeDocs: handleBatchDeleteKnowledgeDocs,
          onReindexKnowledge: handleReindexKnowledge,
          onBatchReparseKnowledge: handleBatchReparseKnowledge,
          onCancelReparseJob: handleCancelReparseJob,
          onSaveRetrievalSettings:
            activeBot?.permissions?.can_edit_definition !== false
              ? handleSaveRetrievalSettings
              : undefined,
          onTestSearchKnowledge: handleTestSearchKnowledge,
          onRefreshKnowledge: () => void fetchKnowledgeDocs(activeBotId),
          onSharedKbsChanged: () => setSharedKbsRefresh((v) => v + 1),
        }}
        onBatchDeleteGuidelines={handleBatchDeleteGuidelines}
        onBatchDeleteMemories={handleBatchDeleteMemories}
        onConsolidateMemories={handleConsolidateMemories}
        latestUndoableConsolidation={latestUndoableConsolidation}
        onUndoConsolidation={handleUndoConsolidation}
        memoryTombstones={memoryTombstones}
        onClearMemoryTombstone={handleClearMemoryTombstone}
      />

      <AgentBotDialogs
        isDeleteConfirmModalOpen={isDeleteConfirmModalOpen}
        activeBot={activeBot}
        isDeletingBot={isDeletingBot}
        deleteConfirmInput={deleteConfirmInput}
        setDeleteConfirmInput={setDeleteConfirmInput}
        onCloseDeleteModal={() => {
          setIsDeleteConfirmModalOpen(false)
          setDeleteConfirmInput('')
        }}
        onConfirmDeleteActiveBot={handleConfirmDeleteActiveBot}
        isCreateBotModalOpen={isCreateBotModalOpen}
        isCreatingBot={isCreatingBot}
        createProgressStage={createProgressStage}
        newBotData={newBotData}
        setNewBotData={setNewBotData}
        userSelectedAvatar={userSelectedAvatar}
        setUserSelectedAvatar={setUserSelectedAvatar}
        selectedTemplateId={selectedTemplateId}
        setSelectedTemplateId={setSelectedTemplateId}
        avatarPresets={BOT_AVATAR_PRESETS}
        botTemplates={botTemplates}
        totalApisCount={totalApisCount}
        availableServices={availableServices}
        inferAvatarFromText={inferAvatarFromText}
        onCloseCreateModal={() => {
          setIsCreateBotModalOpen(false)
          setNewBotData({ name: '', goal: '', avatar: '🤖', service_scope: 'auto' })
          setUserSelectedAvatar(false)
          setSelectedTemplateId(null)
        }}
        onCreateBot={handleCreateBot}
      />

      {/* 5. 查看自编技能代码弹窗 */}
      {isSkillModalOpen && inspectingSkill && (
        <div
          onClick={(e) => {
            if (e.target === e.currentTarget) setIsSkillModalOpen(false)
          }}
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 backdrop-blur-xs p-0 sm:p-4"
        >
          <div className="flex h-dvh sm:h-auto sm:max-h-[90dvh] w-full max-w-3xl flex-col overflow-hidden sm:rounded-lg bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 text-slate-900 dark:text-slate-100 shadow-2xl">
            <header className={dialogStyles.header}>
              <div className="min-w-0">
                <h3 className={`${dialogStyles.title} font-mono text-blue-600 dark:text-blue-400 truncate`}>
                  {inspectingSkill.name}
                </h3>
                <p className={dialogStyles.subtitle}>
                  {inspectingSkill.description || '查看已保存脚本源码、安全扫描报告、历史版本与直接参数调试'}
                </p>
              </div>
              <button
                type="button"
                aria-label="关闭脚本查看"
                onClick={() => setIsSkillModalOpen(false)}
                className={dialogStyles.close}
              >
                <X className="h-5 w-5" />
              </button>
            </header>

            <div className={`${dialogStyles.content} space-y-4`}>
              <LazyBoundary>
                <ScriptSkillReview
                  key={`${activeBotId}:${inspectingSkill.name}`}
                  botId={activeBotId}
                  name={inspectingSkill.name}
                  onChanged={() => { setIsSkillModalOpen(false); loadBotDetails(activeBotId); fetchBots() }}
                  sourceRevision={(inspectingSkill as ScriptSkillItem & { revision?: number }).revision}
                  source={
                    <div className="rounded-lg bg-white dark:bg-slate-950 border border-slate-200 dark:border-slate-800 overflow-hidden">
                      <CodeEditor
                        value={inspectingSkill.code}
                        filename={`${inspectingSkill.name || 'skill'}.py`}
                        label={inspectingSkill.name || '脚本源码'}
                        readOnly
                        height="20rem"
                      />
                    </div>
                  }
                  actions={
                    <div className="flex flex-wrap justify-between items-center gap-3 pt-3 border-t border-slate-200 dark:border-slate-800">
                      <div className="flex items-center gap-3">
                        <span className="text-xs text-slate-500 font-mono">创建于: {inspectingSkill.created_at?.slice(0, 10)}</span>
                        <button
                          type="button"
                          onClick={() => void copyToClipboard(inspectingSkill.code, 'skill-source')}
                          className="text-xs text-slate-500 hover:text-slate-700 dark:text-slate-400 dark:hover:text-slate-200 flex items-center gap-1 cursor-pointer"
                        >
                          <Copy className="h-3.5 w-3.5" />
                          <span>{copiedCodeId === 'skill-source' ? '已复制代码' : '复制代码'}</span>
                        </button>
                      </div>
                      <div className="flex items-center gap-2 ml-auto">
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => {
                            setIsSkillModalOpen(false)
                            setEditingScriptSkill(inspectingSkill)
                            setSkillDraftPayload(null)
                            setIsSaveSkillModalOpen(true)
                          }}
                          className="cursor-pointer"
                        >
                          <Edit3 className="h-3.5 w-3.5 mr-1.5" />
                          编辑脚本
                        </Button>
                        <Button
                          size="sm"
                          onClick={() => {
                            setIsSkillModalOpen(false)
                            handleSendMessage(`运行脚本技能 ${inspectingSkill.name}`)
                          }}
                          className="bg-blue-600 hover:bg-blue-500 text-white cursor-pointer"
                        >
                          在聊天中运行 ▶
                        </Button>
                      </div>
                    </div>
                  }
                />
              </LazyBoundary>
            </div>
          </div>
        </div>
      )}

      {/* 编辑智能体资料弹窗 (名称、头像、描述、能力模式、思考强度) */}
      <AgentEditProfileDialog
        open={isEditProfileModalOpen}
        data={editProfileData}
        onChange={setEditProfileData}
        onClose={() => setIsEditProfileModalOpen(false)}
        onSave={handleSaveProfile}
        saving={isSavingProfile}
        avatarPresets={AVATAR_PRESETS}
        availableServices={availableServices}
      />

      {extensionDialog && (
        <LazyBoundary>
          <ExtensionManagerDialog key={activeBotId} botId={activeBotId} initialConnection={extensionDialog.connectionId} initialPackage={extensionDialog.packageId} initialTab={extensionDialog.tab} initialDraft={extensionDialog.draft} onClose={() => { setExtensionDialog(null); setPackagesRefresh(value => value + 1) }} />
        </LazyBoundary>
      )}

      {isSaveSkillModalOpen && (
        <LazyBoundary>
          <ScriptSkillEditor
            key={`${activeBotId}:${editingScriptSkill?.name || skillDraftPayload?.draft.name || 'new'}`}
            botId={activeBotId}
            skill={editingScriptSkill}
            initialDraft={editingScriptSkill ? null : skillDraftPayload?.draft}
            initialSecurityScan={editingScriptSkill ? null : skillDraftPayload?.securityScan}
            initialAstError={editingScriptSkill ? null : skillDraftPayload?.astError}
            onClose={() => {
              setIsSaveSkillModalOpen(false)
              setSkillDraftPayload(null)
            }}
            onSaved={async () => {
              const botId = activeBotId, at = botRequestEpochRef.current
              setSkillDraftPayload(null)
              await loadBotDetails(botId, at)
              if (!isCurrentBotRequest(botId, at)) return
              setIsSaveSkillModalOpen(false); fetchBots(); setActiveTab('skills'); setIsDrawerOpen(true)
            }}
          />
        </LazyBoundary>
      )}
      <AgentPanelModals
        activeBotId={activeBotId}
        activeBotName={activeBot?.name || activeBotId}
        deletingScriptSkill={deletingScriptSkill}
        deletingScriptBusy={deletingScriptBusy}
        onCancelDeleteSkill={() => setDeletingScriptSkill(null)}
        onConfirmDeleteSkill={(name) => void handleDeleteSkill(name)}
        deletingGuidelineId={deletingGuidelineId}
        deletingMetaBusy={deletingMetaBusy}
        onCancelDeleteGuideline={() => {
          if (!deletingMetaBusy) setDeletingGuidelineId(null)
        }}
        onConfirmDeleteGuideline={(id) => void handleDeleteGuideline(id)}
        deletingMemoryKey={deletingMemoryKey}
        onCancelDeleteMemory={() => {
          if (!deletingMetaBusy) setDeletingMemoryKey(null)
        }}
        onConfirmDeleteMemory={(key) => void handleDeleteMemory(key)}
        pendingConfirm={pendingConfirm}
        onResolveConfirm={resolveConfirm}
        showClearHistoryConfirm={showClearHistoryConfirm}
        isClearingHistory={isClearingHistory}
        onCancelClearHistory={() => {
          if (!isClearingHistory) setShowClearHistoryConfirm(false)
        }}
        onConfirmClearHistory={() => {
          setShowClearHistoryConfirm(false)
          void handleClearHistory()
        }}
        previewImage={previewImage}
        onClosePreviewImage={() => setPreviewImage(null)}
        showApprovalHistory={showApprovalHistory}
        onCloseApprovalHistory={() => setShowApprovalHistory(false)}
        loadingApprovalHistory={loadingApprovalHistory}
        approvalHistory={approvalHistory}
        showTopologyModal={showTopologyModal}
        onCloseTopologyModal={() => setShowTopologyModal(false)}
        onSelectBot={(botId) => {
          setActiveBotId(botId)
          setShowTopologyModal(false)
        }}
        showAutomationsDialog={showAutomationsDialog}
        onCloseAutomationsDialog={() => setShowAutomationsDialog(false)}
        showHistorySearchDialog={showHistorySearchDialog}
        onCloseHistorySearchDialog={() => setShowHistorySearchDialog(false)}
        onInsertHistoryQuote={(quoted) => {
          setInputMessage((prev) => (prev ? `${prev.trimEnd()}\n\n${quoted}` : quoted))
        }}
        showBranchSnapshotDialog={showBranchSnapshotDialog}
        branchSnapshotInitialTab={branchSnapshotInitialTab}
        onCloseBranchSnapshotDialog={() => setShowBranchSnapshotDialog(false)}
        showSubagentsDialog={showSubagentsDialog}
        onCloseSubagentsDialog={() => setShowSubagentsDialog(false)}
        showRewindDialog={showRewindDialog}
        rewindDialogInitial={rewindDialogInitial}
        messages={messages}
        hasMoreHistory={hasMoreHistory}
        isRewindBusy={Boolean(rewindingMessageId)}
        onCloseRewindDialog={() => {
          setShowRewindDialog(false)
          setRewindDialogInitial(null)
        }}
        onConfirmRewind={async ({ messageId, uiMessageId, restoreWorkspace, fallbackPrompt }) =>
          await handleRewindSession({
            messageId,
            uiMessageId,
            restoreWorkspace,
            fallbackPrompt,
          })
        }
        onConfirmSafeFork={async (opts) => await handleForkBeforeMessage(opts)}
        onReloadHistory={() =>
          activeBotId ? loadBotHistory(activeBotId, botRequestEpochRef.current) : undefined
        }
        onReloadFiles={() =>
          activeBotId ? fetchBotFiles(activeBotId) : undefined
        }
        showToast={showToast}
      />

      <ExperienceDistillDialog
        open={Boolean(experienceDialogData && activeBotId)}
        botId={activeBotId}
        data={experienceDialogData}
        onClose={() => setExperienceDialogData(null)}
        onCommitted={(summary, warnings) => {
          showToast({
            type: warnings.length > 0 ? 'warning' : 'success',
            message: warnings.length > 0 ? `${summary}（${warnings[0]}）` : summary,
          })
          fetchBots()
          if (activeBotId) {
            void loadBotDetails(activeBotId)
            void fetchKnowledgeDocs(activeBotId)
          }
        }}
        onOpenSkillDraft={(draft) => {
          setEditingScriptSkill(null)
          setSkillDraftPayload({
            draft: draft as ScriptSkillDraft,
            securityScan: null,
            astError: null,
          })
          setIsSaveSkillModalOpen(true)
        }}
      />

      <ArtifactPreviewDrawer
        file={previewArtifact}
        onClose={() => setPreviewArtifact(null)}
      />

      {citationDrawerTarget && (
        <KbDocDetailDrawer
          open
          kbId={citationDrawerTarget.kbId}
          docId={citationDrawerTarget.docId}
          apiBase={citationDrawerTarget.apiBase}
          initialTab="chunks"
          highlightChunkIndex={citationDrawerTarget.chunkIndex}
          onClose={() => setCitationDrawerTarget(null)}
          onChanged={async () => {
            if (activeBotId) {
              await fetchKnowledgeDocs(activeBotId)
            }
          }}
          showToast={(toast, duration) => showToast(toast, duration)}
        />
      )}
    </div>
  )
}
