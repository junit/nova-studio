import React, { useState, useEffect, useMemo, useRef } from 'react'
import {
  GitFork,
  Share2,
  ArrowRight,
  Bot,
  Sparkles,
  Clock,
  CheckCircle2,
  AlertCircle,
  RefreshCw,
  ExternalLink,
  Layers,
  Activity,
  X,
  ChevronRight,
  ChevronDown,
  Info,
  Zap,
  Play,
  Copy,
  Check,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { copyText } from '@/lib/clipboard'
import { MarkdownView } from '@/components/common/MarkdownView'

export interface OrchestrationEvent {
  orchestration_id?: string
  caller_bot_id: string
  caller_bot_name?: string
  target_bot_id: string
  target_bot_name?: string
  target_avatar?: string
  task: string
  status: 'running' | 'success' | 'error' | 'ready'
  result_preview?: string
  elapsed_seconds?: number
  timestamp?: string
}

export interface TopologyNode {
  id: string
  name: string
  avatar: string
  description?: string
  skills_count?: number
  runs_count?: number
  is_default?: boolean
}

export interface TopologyLink {
  source: string
  target: string
  source_name: string
  target_name: string
  calls_count: number
  last_task: string
  last_status: string
  last_timestamp?: string
  elapsed_seconds?: number
}

export interface DelegationTreeNode {
  delegation_id: string
  caller_bot_id: string
  target_bot_id: string
  depth: number
  status: string
  outcome: string
  step_budget: number
  steps_used: number
  task_preview?: string
}

export interface DelegationTreeSummary {
  root_run_id: string
  nodes: DelegationTreeNode[]
  summary: {
    total_nodes: number
    active_nodes: number
    completed_nodes: number
    failed_nodes: number
    refused_nodes: number
    interrupted_nodes: number
    max_depth: number
    total_steps_used: number
    status: string
    updated_at?: number
  }
}

export interface TopologyData {
  nodes: TopologyNode[]
  links: TopologyLink[]
  recent_events?: OrchestrationEvent[]
  recent_trees?: DelegationTreeSummary[]
}

interface AgentTopologyViewerProps {
  /** 模式: 'inline' (消息卡片就地展示) | 'full' (完整交互网络视图) | 'modal' (弹窗浮层) */
  mode?: 'inline' | 'full' | 'modal'
  /** 行内模式传入的协同记录列表 */
  orchestrations?: OrchestrationEvent[]
  /** 是否处于流式执行中（决定完成后自动折叠为单行标题栏） */
  isStreaming?: boolean
  /** 弹窗模式控制 */
  isOpen?: boolean
  onClose?: () => void
  /** 点击某个节点切换智能体回调 */
  onSelectBot?: (botId: string) => void
  /** 当前选中的智能体 ID */
  activeBotId?: string
}

export const AgentTopologyViewer: React.FC<AgentTopologyViewerProps> = ({
  mode = 'inline',
  orchestrations = [],
  isStreaming = false,
  isOpen = true,
  onClose,
  onSelectBot,
  activeBotId,
}) => {
  const hasRunningOrch = Boolean(
    isStreaming || orchestrations.some((o) => o.status === 'running'),
  )
  const [isCardExpanded, setIsCardExpanded] = useState<boolean>(hasRunningOrch)
  const [userToggledCard, setUserToggledCard] = useState<boolean>(false)
  const [expandedKeys, setExpandedKeys] = useState<Record<string, boolean>>({})
  const [statusFilter, setStatusFilter] = useState<'all' | 'running' | 'error'>('all')
  const [copiedKey, setCopiedKey] = useState<string | null>(null)
  const [topologyData, setTopologyData] = useState<TopologyData | null>(null)

  useEffect(() => {
    if (!userToggledCard) {
      setIsCardExpanded(hasRunningOrch)
    }
  }, [hasRunningOrch, userToggledCard])
  const [loading, setLoading] = useState<boolean>(false)
  const [selectedNode, setSelectedNode] = useState<TopologyNode | null>(null)
  const [hoveredLink, setHoveredLink] = useState<TopologyLink | null>(null)
  const [sidebarTab, setSidebarTab] = useState<'events' | 'trees'>('events')
  const [isDark, setIsDark] = useState<boolean>(() => {
    if (typeof document !== 'undefined') {
      return document.documentElement.classList.contains('dark')
    }
    return false
  })

  // 监听主题变化以动态更新 SVG 和画布配色
  useEffect(() => {
    const checkTheme = () => {
      setIsDark(document.documentElement.classList.contains('dark'))
    }
    checkTheme()
    const observer = new MutationObserver(checkTheme)
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['class'] })
    return () => observer.disconnect()
  }, [])

  // 获取全局拓扑结构
  const fetchTopology = async (signal?: AbortSignal) => {
    try {
      setLoading(true)
      const res = await fetch('/api/agent/topology', { signal })
      if (signal?.aborted) return
      if (res.ok) {
        const data = await res.json()
        if (!signal?.aborted) setTopologyData(data)
      }
    } catch (e: any) {
      if (e?.name !== 'AbortError') console.error('Failed to fetch topology:', e)
    } finally {
      if (!signal?.aborted) setLoading(false)
    }
  }

  useEffect(() => {
    if (mode === 'full' || (mode === 'modal' && isOpen)) {
      const controller = new AbortController()
      void fetchTopology(controller.signal)
      return () => controller.abort()
    }
  }, [mode, isOpen])

  const nodes = topologyData?.nodes || []
  const links = topologyData?.links || []
  const recentEvents = topologyData?.recent_events || []

  // 计算节点圆形分布坐标
  const width = 640
  const height = 440
  const centerX = width / 2
  const centerY = height / 2

  const nodePositions = useMemo(() => {
    const map = new Map<string, { x: number; y: number; node: TopologyNode }>()
    if (nodes.length === 0) return map

    // 默认助手置于中央
    const defaultNode = nodes.find((n) => Boolean(n.is_default)) || nodes[0]
    map.set(defaultNode.id, { x: centerX, y: centerY, node: defaultNode })

    const otherNodes = nodes.filter((n) => n.id !== defaultNode.id)
    const count = otherNodes.length
    const radius = Math.min(centerX, centerY) - 80

    otherNodes.forEach((n, idx) => {
      const angle = (idx / count) * 2 * Math.PI - Math.PI / 2
      const x = centerX + radius * Math.cos(angle)
      const y = centerY + radius * Math.sin(angle)
      map.set(n.id, { x, y, node: n })
    })

    return map
  }, [nodes, centerX, centerY])

  // -------------------------------------------------------------
  // 1. 行内协同链路展示 (Inline Message Card — 进度条 + 筛选 + 一键全展 + 摘要预览)
  // -------------------------------------------------------------
  if (mode === 'inline') {
    if (!orchestrations || orchestrations.length === 0) return null

    const total = orchestrations.length
    const runningCount = orchestrations.filter((o) => o.status === 'running').length
    const errorCount = orchestrations.filter((o) => o.status === 'error').length
    const successCount = orchestrations.filter((o) => o.status === 'success' || o.status === 'ready').length
    const doneCount = successCount + errorCount
    const isParallel = total >= 2

    const elapsedValues = orchestrations
      .map((o) => o.elapsed_seconds)
      .filter((v): v is number => typeof v === 'number' && Number.isFinite(v))
    const maxElapsed = elapsedValues.length > 0 ? Math.max(...elapsedValues) : null

    const progressPct = total > 0 ? Math.round((doneCount / total) * 100) : 0
    const displayBarPct = runningCount > 0 && progressPct < 12 ? 12 : progressPct

    const getKey = (orch: OrchestrationEvent, idx: number) =>
      orch.orchestration_id || `${orch.target_bot_id || orch.target_bot_name}-${idx}`
    const isItemExpanded = (orch: OrchestrationEvent, idx: number) => {
      const k = getKey(orch, idx)
      if (k in expandedKeys) return expandedKeys[k]
      return orch.status === 'error' || total === 1
    }

    const allExpanded = orchestrations.every((o, i) => isItemExpanded(o, i))
    const toggleAllExpanded = () => {
      const nextVal = !allExpanded
      const nextMap: Record<string, boolean> = {}
      orchestrations.forEach((o, i) => {
        nextMap[getKey(o, i)] = nextVal
      })
      setExpandedKeys(nextMap)
    }

    const effectiveFilter: 'all' | 'running' | 'error' =
      (statusFilter === 'running' && runningCount === 0) ||
      (statusFilter === 'error' && errorCount === 0)
        ? 'all'
        : statusFilter

    const indexedItems = orchestrations
      .map((orch, idx) => ({ orch, idx, key: getKey(orch, idx) }))
      .filter(({ orch }) => {
        if (effectiveFilter === 'running') return orch.status === 'running'
        if (effectiveFilter === 'error') return orch.status === 'error'
        return true
      })

    const showFilterPills = total >= 3 || (total >= 2 && errorCount > 0)

    const dotClass = runningCount > 0
      ? 'bg-blue-500'
      : errorCount > 0
      ? 'bg-rose-500'
      : 'bg-emerald-500'
    const barClass = runningCount > 0
      ? 'bg-blue-500 animate-pulse'
      : errorCount > 0
      ? 'bg-amber-500'
      : 'bg-emerald-500'
    const statusSummaryText = runningCount > 0
      ? `已完成 ${doneCount}/${total}`
      : errorCount > 0
      ? `成功 ${successCount} · 异常 ${errorCount}`
      : `已完成 ${total}/${total}`

    const handleCopyPreview = async (key: string, text: string) => {
      const ok = await copyText(text)
      if (!ok) return
      setCopiedKey(key)
      window.setTimeout(() => {
        setCopiedKey((prev) => (prev === key ? null : prev))
      }, 1800)
    }

    const toggleOuterCard = () => {
      setUserToggledCard(true)
      setIsCardExpanded((prev) => !prev)
    }

    if (!isCardExpanded) {
      return (
        <button
          type="button"
          aria-expanded={false}
          onClick={toggleOuterCard}
          className="w-full min-h-[36px] flex items-center justify-between gap-2 px-3 py-1.5 rounded-xl bg-slate-100/70 dark:bg-slate-900/70 hover:bg-slate-200/60 dark:hover:bg-slate-800/80 transition-colors border border-slate-200/70 dark:border-slate-800/80 text-xs select-none cursor-pointer"
        >
          <div className="flex items-center gap-2 flex-1 min-w-0 overflow-hidden">
            <span className="relative flex h-2 w-2 shrink-0">
              {runningCount > 0 && (
                <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-blue-400 opacity-75" />
              )}
              <span className={`relative inline-flex rounded-full h-2 w-2 ${dotClass}`} />
            </span>
            <GitFork className="h-3.5 w-3.5 text-blue-500 shrink-0" />
            <span className="font-semibold text-slate-800 dark:text-slate-100 truncate">
              {isParallel ? '多智能体并行协同' : '智能体协同调度'}
            </span>
            <span
              className={`hidden sm:inline-flex items-center gap-1 rounded-full px-1.5 py-0.2 text-[10px] font-medium font-mono shrink-0 ${
                runningCount > 0
                  ? 'bg-blue-50 text-blue-700 dark:bg-blue-950/60 dark:text-blue-300'
                  : errorCount > 0
                  ? 'bg-rose-50 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300'
                  : 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300'
              }`}
            >
              {statusSummaryText}
            </span>
            {runningCount === 0 && maxElapsed !== null && (
              <span className="hidden sm:inline-flex items-center gap-0.5 text-[10px] font-mono text-slate-400 shrink-0">
                <Clock className="h-2.5 w-2.5" />
                {maxElapsed}s
              </span>
            )}
          </div>
          <span className="flex items-center gap-1 text-[11px] text-blue-600 dark:text-blue-400 shrink-0">
            <span>查看详情</span>
            <ChevronDown className="h-3.5 w-3.5" />
          </span>
        </button>
      )
    }

    return (
      <div className="my-2 rounded-2xl border border-slate-200/90 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-xs overflow-hidden">
        {/* 顶部整体进度条 */}
        <div className="h-1 w-full bg-slate-100 dark:bg-slate-800/80 overflow-hidden">
          <div
            className={`h-full transition-all duration-300 ${barClass}`}
            style={{ width: `${displayBarPct}%` }}
          />
        </div>

        {/* 卡片头部（点击整行可收起） */}
        <div
          role="button"
          tabIndex={0}
          aria-expanded={true}
          onClick={toggleOuterCard}
          onKeyDown={(e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault()
              toggleOuterCard()
            }
          }}
          className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 border-b border-slate-100 dark:border-slate-800/80 bg-slate-50/70 dark:bg-slate-950/40 hover:bg-slate-100/70 dark:hover:bg-slate-900/70 select-none cursor-pointer transition-colors"
        >
          <div className="flex items-center gap-2 min-w-0">
            <span className="relative flex h-2 w-2 shrink-0">
              {runningCount > 0 && (
                <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-blue-400 opacity-75" />
              )}
              <span className={`relative inline-flex rounded-full h-2 w-2 ${dotClass}`} />
            </span>
            <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-800 dark:text-slate-100 min-w-0">
              <GitFork className="h-3.5 w-3.5 text-blue-500 shrink-0" />
              <span className="truncate">{isParallel ? '多智能体并行协同' : '智能体协同调度'}</span>
            </div>
            <span
              className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-medium font-mono shrink-0 ${
                runningCount > 0
                  ? 'bg-blue-50 text-blue-700 dark:bg-blue-950/60 dark:text-blue-300'
                  : errorCount > 0
                  ? 'bg-rose-50 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300'
                  : 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300'
              }`}
            >
              {runningCount > 0 && <RefreshCw className="h-2.5 w-2.5 animate-spin" />}
              <span>{statusSummaryText}</span>
            </span>
            {runningCount === 0 && maxElapsed !== null && (
              <span className="hidden sm:inline-flex items-center gap-0.5 text-[10px] font-mono text-slate-400 shrink-0" title="最慢子任务耗时">
                <Clock className="h-2.5 w-2.5" />
                {maxElapsed}s
              </span>
            )}
          </div>

          <div className="flex items-center gap-1.5 shrink-0" onClick={(e) => e.stopPropagation()}>
            {showFilterPills && (
              <div className="inline-flex items-center rounded-lg border border-slate-200/80 dark:border-slate-700 bg-white dark:bg-slate-900 p-0.5 text-[10px]">
                <button
                  type="button"
                  onClick={() => setStatusFilter('all')}
                  className={`px-2 py-0.5 rounded-md cursor-pointer transition-colors ${
                    effectiveFilter === 'all'
                      ? 'bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900 font-medium'
                      : 'text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200'
                  }`}
                >
                  全部 {total}
                </button>
                {runningCount > 0 && (
                  <button
                    type="button"
                    onClick={() => setStatusFilter('running')}
                    className={`px-2 py-0.5 rounded-md cursor-pointer transition-colors ${
                      effectiveFilter === 'running'
                        ? 'bg-blue-600 text-white font-medium'
                        : 'text-blue-600 dark:text-blue-400 hover:bg-blue-50 dark:hover:bg-blue-950/50'
                    }`}
                  >
                    运行中 {runningCount}
                  </button>
                )}
                {errorCount > 0 && (
                  <button
                    type="button"
                    onClick={() => setStatusFilter('error')}
                    className={`px-2 py-0.5 rounded-md cursor-pointer transition-colors ${
                      effectiveFilter === 'error'
                        ? 'bg-rose-600 text-white font-medium'
                        : 'text-rose-600 dark:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-950/50'
                    }`}
                  >
                    异常 {errorCount}
                  </button>
                )}
              </div>
            )}

            {isParallel && (
              <button
                type="button"
                onClick={toggleAllExpanded}
                className="px-2 py-1 rounded-lg border border-slate-200/80 dark:border-slate-700 bg-white dark:bg-slate-900 text-[10px] font-medium text-slate-600 dark:text-slate-300 hover:border-blue-300 hover:text-blue-600 dark:hover:text-blue-400 cursor-pointer transition-colors"
              >
                {allExpanded ? '全部收起' : '全部展开'}
              </button>
            )}

            <button
              type="button"
              onClick={toggleOuterCard}
              className="inline-flex items-center gap-0.5 pl-1 text-[11px] text-blue-600 dark:text-blue-400 hover:opacity-80 cursor-pointer"
            >
              <span>收起</span>
              <ChevronDown className="h-3.5 w-3.5 rotate-180" />
            </button>
          </div>
        </div>

        {/* 协同子任务卡片列表 */}
        <div
          className={`p-3 ${
            indexedItems.length >= 2 ? 'grid grid-cols-1 md:grid-cols-2 gap-2.5 items-start' : 'space-y-2.5'
          }`}
        >
          {indexedItems.map(({ orch, idx, key: itemKey }) => {
            const isSuccess = orch.status === 'success' || orch.status === 'ready'
            const isRunning = orch.status === 'running'
            const isError = orch.status === 'error'
            const isExpanded = isItemExpanded(orch, idx)
            const canJump = Boolean(
              onSelectBot &&
                orch.target_bot_id &&
                orch.target_bot_id !== activeBotId &&
                orch.target_bot_id !== orch.target_bot_name,
            )
            const targetLabel = orch.target_bot_name || orch.target_bot_id

            return (
              <div
                key={itemKey}
                className={`rounded-xl border overflow-hidden transition-all duration-150 ${
                  isError
                    ? 'border-rose-200/90 dark:border-rose-900/70 bg-rose-50/20 dark:bg-rose-950/10'
                    : isRunning
                    ? 'border-blue-200/90 dark:border-blue-900/70 bg-blue-50/15 dark:bg-blue-950/10'
                    : 'border-slate-200/80 dark:border-slate-800 bg-slate-50/40 dark:bg-slate-950/30 hover:border-slate-300 dark:hover:border-slate-700'
                }`}
              >
                {/* 卡片头部（严格单行不折行） */}
                <div
                  onClick={() =>
                    setExpandedKeys((prev) => ({
                      ...prev,
                      [itemKey]: !isExpanded,
                    }))
                  }
                  className="flex items-center justify-between gap-2 px-3 py-2 cursor-pointer hover:bg-slate-100/60 dark:hover:bg-slate-800/40 transition-colors select-none min-w-0"
                >
                  <div className="flex items-center gap-1.5 flex-1 min-w-0">
                    {!isParallel && (
                      <>
                        <span className="truncate max-w-[84px] text-[11px] font-medium text-slate-500 dark:text-slate-400">
                          {orch.caller_bot_name || '主控助手'}
                        </span>
                        <ArrowRight className={`h-3 w-3 shrink-0 text-slate-400 ${isRunning ? 'animate-pulse text-blue-500' : ''}`} />
                      </>
                    )}
                    <span className="flex h-5 w-5 shrink-0 items-center justify-center rounded-md bg-white dark:bg-slate-800 border border-slate-200/80 dark:border-slate-700 text-xs">
                      {orch.target_avatar || '🤖'}
                    </span>
                    <span
                      className="text-xs font-semibold text-slate-800 dark:text-slate-100 truncate min-w-0"
                      title={`@${targetLabel}`}
                    >
                      @{targetLabel}
                    </span>
                  </div>

                  <div className="flex items-center gap-1.5 shrink-0">
                    {isRunning ? (
                      <span className="inline-flex items-center gap-1 rounded-full bg-blue-100/80 dark:bg-blue-950/80 text-blue-700 dark:text-blue-300 px-1.5 py-0.5 text-[10px] font-medium">
                        <RefreshCw className="h-2.5 w-2.5 animate-spin" />
                        执行中
                      </span>
                    ) : isSuccess ? (
                      <span className="inline-flex items-center gap-0.5 rounded-full bg-emerald-100/80 dark:bg-emerald-950/80 text-emerald-700 dark:text-emerald-300 px-1.5 py-0.5 text-[10px] font-medium">
                        <CheckCircle2 className="h-2.5 w-2.5" />
                        完成
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-0.5 rounded-full bg-rose-100/80 dark:bg-rose-950/80 text-rose-700 dark:text-rose-300 px-1.5 py-0.5 text-[10px] font-medium">
                        <AlertCircle className="h-2.5 w-2.5" />
                        异常
                      </span>
                    )}

                    {typeof orch.elapsed_seconds === 'number' && (
                      <span className="text-[10px] font-mono text-slate-400">
                        {orch.elapsed_seconds}s
                      </span>
                    )}

                    {canJump && (
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation()
                          onSelectBot?.(orch.target_bot_id)
                        }}
                        className="p-1 rounded-md text-slate-400 hover:text-blue-600 hover:bg-blue-50 dark:hover:text-blue-400 dark:hover:bg-blue-950/60 cursor-pointer transition-colors"
                        title="跳转到该助手会话"
                        aria-label={`跳转到 ${targetLabel}`}
                      >
                        <ExternalLink className="h-3 w-3" />
                      </button>
                    )}

                    <ChevronDown
                      className={`h-3.5 w-3.5 text-slate-400 transition-transform duration-150 ${
                        isExpanded ? 'rotate-180' : ''
                      }`}
                    />
                  </div>
                </div>

                {/* 收起态：始终可见的任务摘要与结果预览 */}
                {!isExpanded && (
                  <div
                    onClick={() =>
                      setExpandedKeys((prev) => ({
                        ...prev,
                        [itemKey]: true,
                      }))
                    }
                    className="px-3 pb-2.5 pt-0.5 space-y-1.5 cursor-pointer text-[11px]"
                  >
                    <p className="text-slate-500 dark:text-slate-400 line-clamp-1" title={orch.task}>
                      <span className="text-slate-400 dark:text-slate-500">委派：</span>
                      {orch.task}
                    </p>
                    {isRunning && !orch.result_preview ? (
                      <div className="flex items-center gap-1.5 text-blue-600 dark:text-blue-400">
                        <span className="h-1.5 w-1.5 rounded-full bg-blue-500 animate-pulse shrink-0" />
                        <span>正在独立分析与执行子任务…</span>
                      </div>
                    ) : orch.result_preview ? (
                      <p
                        className={`line-clamp-2 leading-relaxed rounded-lg px-2 py-1 border ${
                          isError
                            ? 'bg-rose-50/70 dark:bg-rose-950/30 border-rose-200/70 dark:border-rose-900/60 text-rose-700 dark:text-rose-300 font-mono'
                            : 'bg-white dark:bg-slate-900 border-slate-200/70 dark:border-slate-800 text-slate-600 dark:text-slate-300'
                        }`}
                      >
                        {orch.result_preview}
                      </p>
                    ) : null}
                  </div>
                )}

                {/* 展开态：完整委派任务 + Markdown 反馈渲染 + 一键复制 */}
                {isExpanded && (
                  <div className="px-3 pb-3 pt-2 border-t border-slate-200/70 dark:border-slate-800 bg-white dark:bg-slate-900 text-xs space-y-2.5">
                    <div className="space-y-1">
                      <span className="text-[10px] font-semibold uppercase tracking-wide text-slate-400">
                        委派任务
                      </span>
                      <div className="p-2 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-200/80 dark:border-slate-800 text-slate-700 dark:text-slate-200 leading-relaxed font-mono text-[11px] break-words whitespace-pre-wrap">
                        {orch.task}
                      </div>
                    </div>

                    {isRunning && !orch.result_preview && (
                      <div className="flex items-center gap-1.5 p-2 rounded-lg bg-blue-50/60 dark:bg-blue-950/30 border border-blue-200/60 dark:border-blue-800/50 text-blue-700 dark:text-blue-300 text-[11px]">
                        <RefreshCw className="h-3 w-3 animate-spin shrink-0" />
                        <span>正在独立分析与执行子任务…</span>
                      </div>
                    )}

                    {orch.result_preview && (
                      <div className="space-y-1">
                        <div className="flex items-center justify-between gap-2">
                          <span
                            className={`text-[10px] font-semibold uppercase tracking-wide ${
                              isError
                                ? 'text-rose-600 dark:text-rose-400'
                                : 'text-emerald-600 dark:text-emerald-400'
                            }`}
                          >
                            {isError ? '协同异常详情' : '协同反馈结果'}
                          </span>
                          <button
                            type="button"
                            onClick={() => void handleCopyPreview(itemKey, orch.result_preview!)}
                            className="inline-flex items-center gap-1 text-[10px] text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 cursor-pointer"
                          >
                            {copiedKey === itemKey ? (
                              <>
                                <Check className="h-2.5 w-2.5 text-emerald-500" />
                                <span className="text-emerald-600 dark:text-emerald-400">已复制</span>
                              </>
                            ) : (
                              <>
                                <Copy className="h-2.5 w-2.5" />
                                <span>复制</span>
                              </>
                            )}
                          </button>
                        </div>

                        {isError ? (
                          <div className="max-h-64 overflow-y-auto p-2.5 rounded-lg border bg-rose-50/70 dark:bg-rose-950/30 border-rose-200/80 dark:border-rose-900/60 text-rose-700 dark:text-rose-300 font-mono text-[11px] leading-relaxed break-words whitespace-pre-wrap">
                            {orch.result_preview}
                          </div>
                        ) : (
                          <div className="max-h-64 overflow-y-auto p-2.5 rounded-lg border bg-slate-50/70 dark:bg-slate-950/60 border-slate-200/80 dark:border-slate-800 text-slate-700 dark:text-slate-200 text-[11px] leading-relaxed">
                            <MarkdownView content={orch.result_preview} />
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      </div>
    )
  }

  // -------------------------------------------------------------
  // 2. 全局网络拓扑图 (Full Graph / Modal)
  // -------------------------------------------------------------

  const content = (
    <div className="flex flex-col h-full w-full bg-white dark:bg-slate-900 text-slate-800 dark:text-slate-100 rounded-2xl overflow-hidden shadow-2xl border border-slate-200 dark:border-slate-800">
      {/* 顶部标题栏 */}
      <div className="flex items-center justify-between px-5 py-3.5 border-b border-slate-200 dark:border-slate-800 bg-slate-50/90 dark:bg-slate-950/80">
        <div className="flex items-center gap-2.5">
          <div className="h-8 w-8 rounded-lg bg-sky-500/10 border border-sky-500/30 flex items-center justify-center text-sky-600 dark:text-sky-400">
            <Share2 className="h-4 w-4" />
          </div>
          <div>
            <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100 flex items-center gap-2">
              多智能体协同网络拓扑 (Agent Orchestration Topology)
              <Badge className="bg-sky-50 text-sky-700 border-sky-200 dark:bg-sky-950 dark:text-sky-300 dark:border-sky-800 text-[10px]">
                {nodes.length} 节点 · {links.length} 调度边
              </Badge>
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              全息展现 Nova Studio 智能助手团队的拓扑协同架构与任务调度流向
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            onClick={() => void fetchTopology()}
            disabled={loading}
            className="h-8 text-xs border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800/80 text-slate-700 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white cursor-pointer"
          >
            <RefreshCw className={`h-3.5 w-3.5 mr-1 ${loading ? 'animate-spin' : ''}`} />
            刷新网络
          </Button>
          {mode === 'modal' && onClose && (
            <button
              onClick={onClose}
              className="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 dark:hover:text-slate-100 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
            >
              <X className="h-4 w-4" />
            </button>
          )}
        </div>
      </div>

      {/* 主视图区：左侧 SVG 拓扑网络 + 右侧协同流向流水 */}
      <div className="flex-1 flex flex-col md:flex-row overflow-hidden min-h-[320px] md:min-h-[460px]">
        {/* 左侧拓扑画布 */}
        <div className="flex-1 relative flex items-center justify-center bg-radial from-slate-50 via-sky-50/30 to-indigo-50/20 dark:from-slate-900 dark:via-[#0a0f1d] dark:to-[#060a14] overflow-hidden select-none">
          {/* 背景高科技网格 */}
          <div
            className="absolute inset-0 opacity-20 pointer-events-none"
            style={{
              backgroundImage: `radial-gradient(${isDark ? '#38bdf8' : '#0284c7'} 1px, transparent 1px)`,
              backgroundSize: '24px 24px',
            }}
          ></div>

          {nodes.length === 0 ? (
            <div className="text-center text-slate-400 dark:text-slate-500 text-xs">
              <Bot className="h-8 w-8 mx-auto mb-2 opacity-40" />
              尚未初始化智能体节点
            </div>
          ) : (
            <svg viewBox={`0 0 ${width} ${height}`} className="w-full h-full max-h-[500px]">
              <defs>
                {/* 连线渐变 */}
                <linearGradient id="linkGradient" x1="0%" y1="0%" x2="100%" y2="100%">
                  <stop offset="0%" stopColor={isDark ? '#38bdf8' : '#0284c7'} stopOpacity={isDark ? 0.8 : 0.75} />
                  <stop offset="100%" stopColor={isDark ? '#818cf8' : '#6366f1'} stopOpacity={isDark ? 0.6 : 0.55} />
                </linearGradient>

                {/* 箭头标记 */}
                <marker
                  id="arrow"
                  viewBox="0 0 10 10"
                  refX="22"
                  refY="5"
                  markerWidth="6"
                  markerHeight="6"
                  orient="auto-start-reverse"
                >
                  <path d="M 0 0 L 10 5 L 0 10 z" fill={isDark ? '#38bdf8' : '#0284c7'} />
                </marker>
              </defs>

              {/* 绘制拓扑连线 */}
              {links.map((link, idx) => {
                const sPos = nodePositions.get(link.source)
                const tPos = nodePositions.get(link.target)
                if (!sPos || !tPos) return null

                // 贝塞尔微弧曲线
                const dx = tPos.x - sPos.x
                const dy = tPos.y - sPos.y
                const dist = Math.sqrt(dx * dx + dy * dy)
                if (dist < 1e-6) return null
                const cx = (sPos.x + tPos.x) / 2 - (dy / dist) * 25
                const cy = (sPos.y + tPos.y) / 2 + (dx / dist) * 25

                const pathData = `M ${sPos.x} ${sPos.y} Q ${cx} ${cy} ${tPos.x} ${tPos.y}`
                const isHovered = hoveredLink?.source === link.source && hoveredLink?.target === link.target

                return (
                  <g
                    key={idx}
                    onMouseEnter={() => setHoveredLink(link)}
                    onMouseLeave={() => setHoveredLink(null)}
                    className="cursor-pointer"
                  >
                    {/* 背景发光加粗线 */}
                    <path
                      d={pathData}
                      fill="none"
                      stroke={isHovered ? (isDark ? '#38bdf8' : '#0284c7') : (isDark ? '#1e293b' : '#e2e8f0')}
                      strokeWidth={isHovered ? 4 : 2}
                      strokeOpacity={isHovered ? 0.6 : 0.8}
                    />
                    {/* 主流向线 */}
                    <path
                      d={pathData}
                      fill="none"
                      stroke={isHovered ? (isDark ? '#60a5fa' : '#0284c7') : 'url(#linkGradient)'}
                      strokeWidth={isHovered ? 2.5 : 1.5}
                      strokeDasharray={link.calls_count > 0 ? '4 2' : '2 2'}
                      markerEnd="url(#arrow)"
                    />
                    {/* 脉冲流动光点动效 */}
                    {link.calls_count > 0 && (
                      <circle r="2.5" fill={isDark ? '#38bdf8' : '#0284c7'}>
                        <animateMotion path={pathData} dur={`${Math.max(2, 6 - link.calls_count)}s`} repeatCount="indefinite" />
                      </circle>
                    )}
                  </g>
                )
              })}

              {/* 绘制智能体节点 */}
              {Array.from(nodePositions.values()).map(({ x, y, node }) => {
                const isCenter = Boolean(node.is_default)
                const isSelected = selectedNode?.id === node.id || activeBotId === node.id

                return (
                  <g
                    key={node.id}
                    transform={`translate(${x}, ${y})`}
                    onClick={() => {
                      setSelectedNode(node)
                      if (onSelectBot) onSelectBot(node.id)
                    }}
                    className="cursor-pointer group"
                  >
                    {/* 外围脉冲光环 */}
                    {isCenter && (
                      <circle
                        r="38"
                        fill="none"
                        stroke={isDark ? '#38bdf8' : '#0284c7'}
                        strokeWidth="1.5"
                        strokeOpacity="0.4"
                        className="animate-ping"
                      />
                    )}

                    {/* 节点底座圆形 */}
                    <circle
                      r={isCenter ? 32 : 26}
                      fill={isDark ? (isCenter ? '#0f172a' : '#1e293b') : (isCenter ? '#ffffff' : '#f8fafc')}
                      stroke={isSelected ? (isDark ? '#38bdf8' : '#0284c7') : isCenter ? (isDark ? '#0284c7' : '#38bdf8') : (isDark ? '#334155' : '#cbd5e1')}
                      strokeWidth={isSelected ? 3 : 1.5}
                      className="transition-all duration-200 group-hover:scale-110 drop-shadow-sm"
                    />

                    {/* Emoji 头像 */}
                    <text
                      textAnchor="middle"
                      dominantBaseline="central"
                      fontSize={isCenter ? '20' : '16'}
                      y="-2"
                      className="select-none pointer-events-none"
                    >
                      {node.avatar || '🤖'}
                    </text>

                    {/* 节点名称 */}
                    <text
                      textAnchor="middle"
                      y={isCenter ? 44 : 38}
                      fontSize="11"
                      fontWeight="500"
                      fill={isSelected ? (isDark ? '#38bdf8' : '#0284c7') : (isDark ? '#e2e8f0' : '#334155')}
                      className="select-none"
                    >
                      {node.name}
                    </text>

                    {/* 技能数徽标 */}
                    {node.skills_count && node.skills_count > 0 ? (
                      <g transform="translate(18, -18)">
                        <circle r="8" fill="#0284c7" />
                        <text
                          textAnchor="middle"
                          dominantBaseline="central"
                          fontSize="9"
                          fill="#ffffff"
                          fontWeight="bold"
                        >
                          {node.skills_count}
                        </text>
                      </g>
                    ) : null}
                  </g>
                )
              })}
            </svg>
          )}

          {/* 浮动节点/连线详情卡片 */}
          {hoveredLink && (
            <div className="absolute bottom-4 left-4 p-3 rounded-xl bg-white/95 dark:bg-slate-950/90 border border-slate-200 dark:border-sky-800/80 text-xs text-slate-700 dark:text-slate-200 shadow-xl max-w-xs backdrop-blur-md">
              <div className="flex items-center gap-2 mb-1 text-sky-600 dark:text-sky-400 font-semibold">
                <Zap className="h-3.5 w-3.5" />
                <span>协同调度链路</span>
              </div>
              <div className="text-[11px] space-y-1">
                <div>
                  <span className="text-slate-400 dark:text-slate-500">调用方:</span> {hoveredLink.source_name}
                </div>
                <div>
                  <span className="text-slate-400 dark:text-slate-500">受托方:</span> {hoveredLink.target_name}
                </div>
                <div>
                  <span className="text-slate-400 dark:text-slate-500">累计调用:</span>{' '}
                  <span className="font-mono text-sky-600 dark:text-sky-300 font-bold">{hoveredLink.calls_count} 次</span>
                </div>
                {hoveredLink.last_task && (
                  <div>
                    <span className="text-slate-400 dark:text-slate-500">最新任务:</span> {hoveredLink.last_task}
                  </div>
                )}
              </div>
            </div>
          )}
        </div>

        {/* 右侧协同流水与详情边栏 */}
        <div className="w-full md:w-80 border-t md:border-t-0 md:border-l border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/60 p-4 flex flex-col overflow-y-auto">
          {selectedNode ? (
            <div className="space-y-4">
              <div className="flex items-center justify-between pb-3 border-b border-slate-200 dark:border-slate-800">
                <div className="flex items-center gap-2">
                  <span className="text-2xl">{selectedNode.avatar}</span>
                  <div>
                    <h4 className="text-sm font-semibold text-slate-800 dark:text-slate-100">{selectedNode.name}</h4>
                    <span className="text-[10px] font-mono text-sky-600 dark:text-sky-400">{selectedNode.id}</span>
                  </div>
                </div>
                {onSelectBot && (
                  <Button
                    size="sm"
                    onClick={() => onSelectBot(selectedNode.id)}
                    className="h-7 text-xs bg-sky-600 hover:bg-sky-500 text-white cursor-pointer"
                  >
                    切换至该智能体
                  </Button>
                )}
              </div>

              <div className="text-xs space-y-2 text-slate-600 dark:text-slate-300">
                <div>
                  <span className="text-slate-400 dark:text-slate-500 block mb-0.5">职责定位</span>
                  <p className="leading-relaxed bg-white dark:bg-slate-900/80 p-2 rounded-lg border border-slate-200 dark:border-slate-800 text-[11px] text-slate-700 dark:text-slate-300">
                    {selectedNode.description || '协助处理专业 IM 业务需求'}
                  </p>
                </div>

                <div className="grid grid-cols-2 gap-2 pt-1 font-mono text-[11px]">
                  <div className="p-2 rounded-lg bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800">
                    <span className="text-slate-400 dark:text-slate-500 text-[10px] block">专属技能数</span>
                    <span className="text-sky-600 dark:text-sky-400 font-bold text-sm">{selectedNode.skills_count || 0}</span>
                  </div>
                  <div className="p-2 rounded-lg bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800">
                    <span className="text-slate-400 dark:text-slate-500 text-[10px] block">累计运行任务</span>
                    <span className="text-emerald-600 dark:text-emerald-400 font-bold text-sm">{selectedNode.runs_count || 0}</span>
                  </div>
                </div>
              </div>
            </div>
          ) : (
            <div className="space-y-3">
              <div className="flex items-center justify-between gap-2 pb-2 border-b border-slate-200 dark:border-slate-800">
                <div className="inline-flex rounded-lg bg-slate-200/70 dark:bg-slate-900 p-0.5 text-[11px]">
                  <button
                    type="button"
                    onClick={() => setSidebarTab('events')}
                    className={`px-2 py-1 rounded-md font-medium transition-colors cursor-pointer ${
                      sidebarTab === 'events'
                        ? 'bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 shadow-2xs'
                        : 'text-slate-500 hover:text-slate-700 dark:text-slate-400 dark:hover:text-slate-200'
                    }`}
                  >
                    协同流水
                  </button>
                  <button
                    type="button"
                    onClick={() => setSidebarTab('trees')}
                    className={`px-2 py-1 rounded-md font-medium transition-colors cursor-pointer flex items-center gap-1 ${
                      sidebarTab === 'trees'
                        ? 'bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 shadow-2xs'
                        : 'text-slate-500 hover:text-slate-700 dark:text-slate-400 dark:hover:text-slate-200'
                    }`}
                  >
                    委派树追踪
                    {(topologyData?.recent_trees?.length || 0) > 0 && (
                      <span className="text-[10px] font-mono text-sky-600 dark:text-sky-400">
                        {topologyData?.recent_trees?.length}
                      </span>
                    )}
                  </button>
                </div>
                <Activity className="h-3.5 w-3.5 text-sky-600 dark:text-sky-400 shrink-0" />
              </div>

              {sidebarTab === 'trees' ? (
                (topologyData?.recent_trees?.length || 0) === 0 ? (
                  <div className="text-center text-slate-400 dark:text-slate-500 text-xs py-10">
                    暂无持久化委派状态树记录。
                    <p className="mt-1 text-[11px]">当智能体触发多层协同或预算保护时，状态与步数消耗会实时落盘于此。</p>
                  </div>
                ) : (
                  <div className="divide-y divide-slate-200 dark:divide-slate-800 border border-slate-200 dark:border-slate-800 rounded-lg bg-white dark:bg-slate-900/80">
                    {topologyData!.recent_trees!.map((tree) => {
                      const statusStyle =
                        tree.summary.status === 'completed'
                          ? 'text-emerald-700 dark:text-emerald-400'
                          : tree.summary.status === 'running'
                            ? 'text-amber-600 dark:text-amber-400'
                            : 'text-rose-600 dark:text-rose-400'
                      return (
                        <div key={tree.root_run_id} className="p-2.5 text-xs space-y-1.5">
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-mono text-[10px] text-slate-500 dark:text-slate-400 truncate">
                              {tree.root_run_id}
                            </span>
                            <span className={`text-[10px] font-medium shrink-0 ${statusStyle}`}>
                              {tree.summary.status}
                            </span>
                          </div>
                          <div className="flex items-center gap-3 text-[10px] text-slate-500 dark:text-slate-400 font-mono">
                            <span>节点 {tree.summary.total_nodes}</span>
                            <span>深度 {tree.summary.max_depth}</span>
                            <span>步数 {tree.summary.total_steps_used}</span>
                          </div>
                          <div className="space-y-1 pt-0.5">
                            {tree.nodes.slice(0, 6).map((node) => (
                              <div
                                key={node.delegation_id}
                                className="flex items-center justify-between gap-2 text-[11px] text-slate-700 dark:text-slate-300"
                              >
                                <span className="truncate">
                                  {'·'.repeat(Math.max(0, node.depth - 1))} {node.caller_bot_id} → {node.target_bot_id}
                                </span>
                                <span className="font-mono text-[10px] text-slate-400 shrink-0">
                                  {node.status} ({node.steps_used}/{node.step_budget})
                                </span>
                              </div>
                            ))}
                          </div>
                        </div>
                      )
                    })}
                  </div>
                )
              ) : recentEvents.length === 0 ? (
                <div className="text-center text-slate-400 dark:text-slate-500 text-xs py-10">
                  暂无协同调用历史。
                  <p className="mt-1 text-[11px]">在对话中让助手指挥其他智能体（例如“让风控官排查违规”），即可自动生成协同链路。</p>
                </div>
              ) : (
                <div className="space-y-2.5">
                  {recentEvents.map((ev, idx) => (
                    <div
                      key={idx}
                      className="p-2.5 rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/80 text-xs space-y-1.5 hover:border-sky-300 dark:hover:border-sky-800 transition-colors shadow-2xs"
                    >
                      <div className="flex items-center justify-between text-[11px]">
                        <span className="font-semibold text-slate-800 dark:text-slate-200">
                          🤖 {ev.caller_bot_name || ev.caller_bot_id} → {ev.target_avatar} {ev.target_bot_name || ev.target_bot_id}
                        </span>
                        <span className="text-slate-400 dark:text-slate-500 font-mono text-[10px]">{ev.timestamp || ''}</span>
                      </div>
                      <p className="text-slate-600 dark:text-slate-400 text-[11px] font-mono truncate">{ev.task}</p>
                      {ev.result_preview && (
                        <p className="text-emerald-700 dark:text-emerald-400/90 text-[10px] truncate bg-emerald-50 dark:bg-emerald-950/30 px-1.5 py-0.5 rounded border border-emerald-200 dark:border-emerald-900/50">
                          {ev.result_preview}
                        </p>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  )

  if (mode === 'modal') {
    if (!isOpen) return null
    return (
      <div className="fixed inset-0 z-50 flex items-center justify-center p-2 sm:p-4 bg-black/40 dark:bg-slate-950/80 backdrop-blur-sm animate-in fade-in duration-200">
        <div className="w-full max-w-4xl max-h-[92vh] sm:max-h-[85vh] h-full sm:h-[640px] shadow-2xl rounded-2xl overflow-hidden flex flex-col">
          {content}
        </div>
      </div>
    )
  }

  return content
}
