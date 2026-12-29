import React from 'react'
import {
  AtSign,
  Blocks,
  Check,
  ChevronDown,
  Clock,
  Cpu,
  ExternalLink,
  FileText,
  FolderOpen,
  GitBranch,
  Globe,
  History,
  Layers,
  Loader2,
  Maximize2,
  Menu,
  MessageSquare,
  MessageSquarePlus,
  Minimize2,
  Monitor,
  MoreHorizontal,
  Plug,
  Search,
  Server,
  Settings,
  Share2,
  Shield,
  Terminal,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { getServiceMeta } from '@/lib/defaults'
import { getServiceProtocolMeta } from '@/lib/protocol-ui-adapters'
import type { CloudService } from '@/stores/apiStore'
import type { BotSummary } from './drawer/types'

export interface AgentChatHeaderProps {
  isMobile: boolean
  onOpenMobileList: () => void
  isLoadingBots: boolean
  activeBot: BotSummary | null
  activeBotId: string
  availableServices: CloudService[]
  isSwitchingScope: boolean
  showModeMenu: boolean
  setShowModeMenu: React.Dispatch<React.SetStateAction<boolean>>
  modeMenuRef: React.RefObject<HTMLDivElement | null>
  onQuickSwitchServiceScope: (scope: string) => void | Promise<void>
  chatWidthMode: 'standard' | 'wide'
  onToggleChatWidth: () => void
  isStartingNewTopic: boolean
  isClearingHistory: boolean
  onNewTopic: () => void
  onRequestClearHistory: () => void
  isDrawerOpen: boolean
  onToggleDrawer: () => void
  showMoreMenu: boolean
  setShowMoreMenu: React.Dispatch<React.SetStateAction<boolean>>
  moreMenuRef: React.RefObject<HTMLDivElement | null>
  isExporting: boolean
  isLightweightMode: boolean
  showBrowserButton?: boolean
  hasActiveLiveBrowser?: boolean
  liveBrowserTakeover?: boolean
  browserDrawerOpen?: boolean
  isLocalBrowser?: boolean
  startingLiveBrowser?: boolean
  onOpenOrStartBrowser?: () => void
  showTerminalButton?: boolean
  terminalOpen?: boolean
  terminalConnected?: boolean
  onToggleTerminal?: () => void
  onOpenExtensions: () => void
  onOpenTopology: () => void
  onOpenSubagents?: () => void
  onOpenApprovalHistory: () => void
  onOpenHistorySearch: () => void
  onOpenWorkspace?: () => void
  onOpenBranchesAndSnapshots?: () => void
  onOpenAutomations: () => void
  onExportChat: (format: 'html' | 'markdown') => void
  onPreviewHtml: () => void
}

export const AgentChatHeader: React.FC<AgentChatHeaderProps> = ({
  isMobile,
  onOpenMobileList,
  isLoadingBots,
  activeBot,
  activeBotId,
  availableServices,
  isSwitchingScope,
  showModeMenu,
  setShowModeMenu,
  modeMenuRef,
  onQuickSwitchServiceScope,
  chatWidthMode,
  onToggleChatWidth,
  isStartingNewTopic,
  isClearingHistory,
  onNewTopic,
  onRequestClearHistory,
  isDrawerOpen,
  onToggleDrawer,
  showMoreMenu,
  setShowMoreMenu,
  moreMenuRef,
  isExporting,
  isLightweightMode,
  showBrowserButton = false,
  hasActiveLiveBrowser = false,
  liveBrowserTakeover = false,
  browserDrawerOpen = false,
  isLocalBrowser = false,
  startingLiveBrowser = false,
  onOpenOrStartBrowser,
  showTerminalButton = false,
  terminalOpen = false,
  terminalConnected = false,
  onToggleTerminal,
  onOpenExtensions,
  onOpenTopology,
  onOpenSubagents,
  onOpenApprovalHistory,
  onOpenHistorySearch,
  onOpenWorkspace,
  onOpenBranchesAndSnapshots,
  onOpenAutomations,
  onExportChat,
  onPreviewHtml,
}) => {
  return (
    <div className="h-14 border-b border-slate-200 dark:border-slate-800 bg-white/80 dark:bg-slate-900/80 px-3 sm:px-4 flex items-center justify-between backdrop-blur-sm z-20 shrink-0 min-w-0">
      <div className="flex items-center gap-2 min-w-0 flex-1">
        {isMobile && (
          <button
            type="button"
            onClick={onOpenMobileList}
            className="lg:hidden flex items-center justify-center h-8 w-8 rounded-lg border border-slate-200 dark:border-slate-750 bg-white dark:bg-slate-800 text-slate-700 dark:text-slate-200 shrink-0 cursor-pointer shadow-2xs hover:border-blue-400"
            title="打开智能体列表"
          >
            <Menu className="h-4 w-4 text-blue-600 dark:text-blue-400" />
          </button>
        )}
        <div
          onClick={onToggleDrawer}
          className="flex items-center gap-2 min-w-0 cursor-pointer group"
          title="点击打开设置与智能体详情"
        >
          {isLoadingBots && !activeBot ? (
            <div className="flex items-center gap-2 min-w-0">
              <div className="w-6 h-6 rounded-lg bg-slate-200/80 dark:bg-slate-800 animate-pulse shrink-0" />
              <div className="space-y-1.5">
                <div className="h-3.5 w-28 rounded bg-slate-200/80 dark:bg-slate-800 animate-pulse" />
                <div className="h-2.5 w-44 rounded bg-slate-200/60 dark:bg-slate-800/70 animate-pulse" />
              </div>
            </div>
          ) : (
            <>
              <span className="text-xl group-hover:scale-105 transition-transform shrink-0">{activeBot?.avatar || '🤖'}</span>
              <div className="min-w-0">
                <div className="flex items-center gap-1.5 sm:gap-2 flex-wrap">
                  <h2 className="text-xs sm:text-sm font-bold text-slate-900 dark:text-slate-100 group-hover:text-blue-600 dark:group-hover:text-blue-400 transition-colors truncate">
                    <span>{activeBot?.name || '智能体助手'}</span>
                  </h2>
                  {activeBot?.readonly_definition ? (
                    activeBot?.can_create_bots || activeBot?.is_default ? (
                      <Badge variant="secondary" className="font-mono text-[9px] px-1.5 py-0 bg-amber-50 text-amber-700 dark:bg-amber-950 dark:text-amber-300 border border-amber-200 dark:border-amber-800 font-semibold shrink-0">
                        孵化核心 · 全量业务
                      </Badge>
                    ) : (
                      <Badge variant="secondary" className="font-mono text-[9px] px-1.5 py-0 bg-blue-50 text-blue-700 dark:bg-blue-950 dark:text-blue-300 border border-blue-200 dark:border-blue-800 shrink-0">
                        专属域 · {getServiceMeta(availableServices, (activeBot?.service_scope || 'all').toLowerCase()).shortName}
                      </Badge>
                    )
                  ) : activeBot ? (() => {
                    const currentScope = (activeBot.service_scope || 'all').toLowerCase()
                    const isModeReadonly = isSwitchingScope || activeBot?.permissions?.can_edit_definition === false
                    const matchedSvc = availableServices.find((s) => s.id.toLowerCase() === currentScope)
                    const triggerTone = currentScope === 'none'
                      ? 'bg-emerald-50/90 hover:bg-emerald-100/80 dark:bg-emerald-950/60 dark:hover:bg-emerald-950/90 text-emerald-700 dark:text-emerald-300 border-emerald-200/90 dark:border-emerald-800/80'
                      : currentScope === 'all'
                      ? 'bg-blue-50/90 hover:bg-blue-100/80 dark:bg-blue-950/60 dark:hover:bg-blue-950/90 text-blue-700 dark:text-blue-300 border-blue-200/90 dark:border-blue-800/80'
                      : 'bg-indigo-50/90 hover:bg-indigo-100/80 dark:bg-indigo-950/60 dark:hover:bg-indigo-950/90 text-indigo-700 dark:text-indigo-300 border-indigo-200/90 dark:border-indigo-800/80'
                    const activeLabel = currentScope === 'none'
                      ? '轻量对话'
                      : currentScope === 'all'
                      ? '全量业务'
                      : `仅 ${matchedSvc?.shortName || matchedSvc?.name || activeBot.service_scope}`
                    const selectScope = (nextScope: string, event: React.MouseEvent) => {
                      event.stopPropagation()
                      setShowModeMenu(false)
                      if (nextScope !== currentScope) {
                        void onQuickSwitchServiceScope(nextScope)
                      }
                    }

                    return (
                      <div
                        className="relative shrink-0"
                        ref={modeMenuRef}
                        onClick={(e) => e.stopPropagation()}
                      >
                        <button
                          type="button"
                          aria-label="即时切换能力模式"
                          aria-haspopup="listbox"
                          aria-expanded={showModeMenu}
                          data-service-scope={currentScope}
                          disabled={isModeReadonly}
                          onClick={(e) => {
                            e.stopPropagation()
                            setShowMoreMenu(false)
                            setShowModeMenu((prev) => !prev)
                          }}
                          title="实时切换当前智能体运行模式（下一轮对话即刻生效，保留人设与历史）"
                          className={`inline-flex items-center gap-1 h-6 px-2 rounded-full text-[11px] font-medium border transition-colors cursor-pointer whitespace-nowrap disabled:opacity-50 disabled:cursor-not-allowed ${triggerTone}`}
                        >
                          {currentScope === 'none' ? (
                            <MessageSquare className="h-3 w-3 shrink-0" />
                          ) : currentScope === 'all' ? (
                            <Layers className="h-3 w-3 shrink-0" />
                          ) : getServiceProtocolMeta(matchedSvc).isExternal ? (
                            <Plug className="h-3 w-3 shrink-0" />
                          ) : (
                            <Server className="h-3 w-3 shrink-0" />
                          )}
                          <span>{activeLabel}</span>
                          {isSwitchingScope ? (
                            <Loader2 className="h-3 w-3 shrink-0 animate-spin opacity-70" />
                          ) : (
                            <ChevronDown className={`h-3 w-3 shrink-0 opacity-65 transition-transform duration-150 ${showModeMenu ? 'rotate-180' : ''}`} />
                          )}
                        </button>

                        {showModeMenu && (
                          <div
                            role="listbox"
                            aria-label="能力模式选项"
                            className="absolute left-0 top-full mt-1.5 w-64 max-h-80 overflow-y-auto bg-white dark:bg-slate-900 rounded-xl border border-slate-200 dark:border-slate-800 shadow-xl p-1.5 z-50 text-xs space-y-0.5 animate-in fade-in duration-100"
                          >
                            <div className="px-2 pt-1 pb-0.5 text-[10px] font-semibold text-slate-400 uppercase tracking-wider">
                              通用运行模式
                            </div>

                            <button
                              type="button"
                              role="option"
                              aria-selected={currentScope === 'none'}
                              data-scope-option="none"
                              onClick={(e) => selectScope('none', e)}
                              className={`w-full flex items-center gap-2.5 px-2 py-1.5 rounded-lg text-left cursor-pointer transition-colors ${
                                currentScope === 'none'
                                  ? 'bg-emerald-50/80 dark:bg-emerald-950/50 text-emerald-800 dark:text-emerald-200'
                                  : 'hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200'
                              }`}
                            >
                              <span className="h-6 w-6 rounded-md bg-emerald-100/90 dark:bg-emerald-900/60 text-emerald-600 dark:text-emerald-300 flex items-center justify-center shrink-0">
                                <MessageSquare className="h-3.5 w-3.5" />
                              </span>
                              <div className="flex-1 min-w-0">
                                <div className="font-semibold text-slate-900 dark:text-slate-100">轻量对话</div>
                                <div className="text-[10px] text-slate-400 truncate">纯自然沟通、长期记忆与文档知识库</div>
                              </div>
                              {currentScope === 'none' && <Check className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400 shrink-0" />}
                            </button>

                            <button
                              type="button"
                              role="option"
                              aria-selected={currentScope === 'all'}
                              data-scope-option="all"
                              onClick={(e) => selectScope('all', e)}
                              className={`w-full flex items-center gap-2.5 px-2 py-1.5 rounded-lg text-left cursor-pointer transition-colors ${
                                currentScope === 'all'
                                  ? 'bg-blue-50/80 dark:bg-blue-950/50 text-blue-800 dark:text-blue-200'
                                  : 'hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200'
                              }`}
                            >
                              <span className="h-6 w-6 rounded-md bg-blue-100/90 dark:bg-blue-900/60 text-blue-600 dark:text-blue-300 flex items-center justify-center shrink-0">
                                <Layers className="h-3.5 w-3.5" />
                              </span>
                              <div className="flex-1 min-w-0">
                                <div className="font-semibold text-slate-900 dark:text-slate-100">全量业务</div>
                                <div className="text-[10px] text-slate-400 truncate">挂载全部业务接口与 Python 代码沙箱</div>
                              </div>
                              {currentScope === 'all' && <Check className="h-3.5 w-3.5 text-blue-600 dark:text-blue-400 shrink-0" />}
                            </button>

                            {(availableServices.length > 0 || (activeBot.service_scope && !['none', 'all'].includes(currentScope) && !matchedSvc)) && (
                              <>
                                <div className="h-px bg-slate-100 dark:bg-slate-800 my-1" />
                                <div className="px-2 pt-0.5 pb-0.5 text-[10px] font-semibold text-slate-400 uppercase tracking-wider">
                                  指定单一业务域
                                </div>
                                {availableServices.map((svc) => {
                                  const svcId = svc.id.toLowerCase()
                                  const isSelected = currentScope === svcId
                                  return (
                                    <button
                                      key={svc.id}
                                      type="button"
                                      role="option"
                                      aria-selected={isSelected}
                                      data-scope-option={svcId}
                                      onClick={(e) => selectScope(svcId, e)}
                                      className={`w-full flex items-center gap-2.5 px-2 py-1.5 rounded-lg text-left cursor-pointer transition-colors ${
                                        isSelected
                                          ? 'bg-indigo-50/80 dark:bg-indigo-950/50 text-indigo-800 dark:text-indigo-200'
                                          : 'hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200'
                                      }`}
                                    >
                                      <span className="h-6 w-6 rounded-md bg-slate-100 dark:bg-slate-800 text-indigo-600 dark:text-indigo-300 flex items-center justify-center shrink-0">
                                        {getServiceProtocolMeta(svc).isExternal ? <Plug className="h-3.5 w-3.5" /> : <Server className="h-3.5 w-3.5" />}
                                      </span>
                                      <div className="flex-1 min-w-0">
                                        <div className="font-semibold text-slate-900 dark:text-slate-100 truncate">
                                          仅 {svc.shortName || svc.name}
                                        </div>
                                        <div className="text-[10px] text-slate-400 truncate">
                                          {svc.id} · {getServiceProtocolMeta(svc).label}
                                        </div>
                                      </div>
                                      {isSelected && <Check className="h-3.5 w-3.5 text-indigo-600 dark:text-indigo-400 shrink-0" />}
                                    </button>
                                  )
                                })}
                                {activeBot.service_scope && !['none', 'all'].includes(currentScope) && !matchedSvc && (
                                  <button
                                    type="button"
                                    role="option"
                                    aria-selected={true}
                                    data-scope-option={currentScope}
                                    onClick={(e) => selectScope(currentScope, e)}
                                    className="w-full flex items-center gap-2.5 px-2 py-1.5 rounded-lg text-left cursor-pointer transition-colors bg-indigo-50/80 dark:bg-indigo-950/50 text-indigo-800 dark:text-indigo-200"
                                  >
                                    <span className="h-6 w-6 rounded-md bg-slate-100 dark:bg-slate-800 text-indigo-600 dark:text-indigo-300 flex items-center justify-center shrink-0">
                                      <Plug className="h-3.5 w-3.5" />
                                    </span>
                                    <div className="flex-1 min-w-0">
                                      <div className="font-semibold text-slate-900 dark:text-slate-100 truncate">
                                        仅 {activeBot.service_scope}
                                      </div>
                                      <div className="text-[10px] text-slate-400 truncate">{currentScope}</div>
                                    </div>
                                    <Check className="h-3.5 w-3.5 text-indigo-600 dark:text-indigo-400 shrink-0" />
                                  </button>
                                )}
                              </>
                            )}
                          </div>
                        )}
                      </div>
                    )
                  })() : null}
                  {(activeBot?.service_scope || 'all').toLowerCase() !== 'none' &&
                    activeBot?.runtime_profile?.delegation_enabled !== false && (
                      <Badge variant="outline" className="text-[9px] px-1.5 py-0 text-slate-500 border-slate-200 dark:border-slate-800 hidden xl:inline-flex items-center gap-1 font-normal" title="无需输入 @ 符号，直接在对话中使用自然语言（如'让风控官查违规'）即可自动调度协同">
                        <AtSign className="h-2.5 w-2.5 text-blue-500" />
                        <span>支持自然语言协同</span>
                      </Badge>
                    )}
                </div>
                <p className="text-[10px] text-slate-400 truncate max-w-xs sm:max-w-md">
                  {activeBot?.description ||
                    ((activeBot?.service_scope || 'all').toLowerCase() === 'none'
                      ? '轻量对话模式 · 聚焦自然沟通、长期记忆与文档知识库'
                      : '统一业务接口网关与自动化运维代码编排')}
                </p>
              </div>
            </>
          )}
        </div>
      </div>

      <div className="flex items-center gap-1 sm:gap-1.5 shrink-0">
        {showBrowserButton && onOpenOrStartBrowser && (
          <Button
            variant="outline"
            size="sm"
            onClick={onOpenOrStartBrowser}
            disabled={startingLiveBrowser}
            aria-pressed={browserDrawerOpen || hasActiveLiveBrowser}
            className={`h-8 px-2 sm:px-2.5 text-xs font-medium cursor-pointer ${
              hasActiveLiveBrowser
                ? 'bg-sky-50 dark:bg-sky-950/50 text-sky-700 dark:text-sky-300 border-sky-300 dark:border-sky-700'
                : 'text-slate-700 dark:text-slate-300 hover:text-sky-600 dark:hover:text-sky-400'
            }`}
            aria-label={
              browserDrawerOpen
                ? isLocalBrowser
                  ? '收起本机浏览器预览'
                  : '收起实时浏览器'
                : hasActiveLiveBrowser
                ? isLocalBrowser
                  ? '打开本机浏览器预览'
                  : '打开实时浏览器'
                : isLocalBrowser
                ? '打开本机 Chrome 扩展'
                : '启动隔离浏览器'
            }
            title={
              browserDrawerOpen
                ? isLocalBrowser
                  ? '收起本机 Chrome 预览（扩展保持连接）'
                  : '收起实时浏览器（容器保持运行）'
                : hasActiveLiveBrowser
                ? liveBrowserTakeover
                  ? isLocalBrowser
                    ? '本机 Chrome 已暂停等待你操作 — 点击打开'
                    : '隔离浏览器运行中（人工操控中）— 点击打开'
                  : isLocalBrowser
                  ? '本机 Chrome 专属任务运行中 — 点击打开'
                  : '隔离浏览器运行中 — 点击打开'
                : isLocalBrowser
                ? '已连接本机 Chrome 扩展 — 点击打开预览（默认右下角小窗）'
                : '无需发消息，直接启动隔离浏览器（默认右下角小窗）'
            }
          >
            {startingLiveBrowser ? (
              <Loader2 className="h-3.5 w-3.5 sm:mr-1 animate-spin text-sky-600" />
            ) : (
              <span className="relative inline-flex items-center sm:mr-1">
                <Monitor className="h-3.5 w-3.5" />
                {hasActiveLiveBrowser && (
                  <span
                    className={`absolute -top-0.5 -right-0.5 h-1.5 w-1.5 rounded-full animate-pulse ${
                      liveBrowserTakeover ? 'bg-amber-500' : 'bg-emerald-500'
                    }`}
                  />
                )}
              </span>
            )}
            <span className="hidden sm:inline">{startingLiveBrowser ? '启动中' : '浏览器'}</span>
          </Button>
        )}

        {showTerminalButton && onToggleTerminal && (
          <Button
            variant="outline"
            size="sm"
            onClick={onToggleTerminal}
            className={`h-8 px-2 sm:px-2.5 text-xs font-medium cursor-pointer ${
              terminalOpen
                ? 'bg-emerald-50 dark:bg-emerald-950/50 text-emerald-700 dark:text-emerald-300 border-emerald-300 dark:border-emerald-700'
                : 'text-slate-700 dark:text-slate-300 hover:text-emerald-600 dark:hover:text-emerald-400'
            }`}
            aria-label="打开沙箱终端"
            title="打开交互式沙箱终端（与智能体共享容器 /work）"
          >
            <span className="relative inline-flex items-center sm:mr-1">
              <Terminal className="h-3.5 w-3.5" />
              {terminalConnected && (
                <span className="absolute -top-0.5 -right-0.5 h-1.5 w-1.5 rounded-full bg-emerald-500" />
              )}
            </span>
            <span className="hidden sm:inline">终端</span>
          </Button>
        )}

        <Button
          variant="outline"
          size="sm"
          onClick={onNewTopic}
          disabled={isStartingNewTopic || isClearingHistory}
          className="h-8 px-2 sm:px-2.5 text-xs font-medium text-slate-700 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400 cursor-pointer"
          aria-label="开启新话题"
          title="开启新话题（保留历史与记忆，开启一段新对话）"
        >
          <MessageSquarePlus className="h-3.5 w-3.5 sm:mr-1" />
          <span className="hidden sm:inline">{isStartingNewTopic ? '切换中' : '新话题'}</span>
        </Button>

        {activeBotId && onOpenWorkspace && (
          <Button
            variant="outline"
            size="sm"
            onClick={onOpenWorkspace}
            className="h-8 px-2 sm:px-2.5 text-xs font-medium text-slate-700 dark:text-slate-300 hover:text-indigo-600 dark:hover:text-indigo-400 cursor-pointer"
            aria-label="打开智能体工作区"
            title="打开工作区（笔记、草稿、脚本与产出文件）"
          >
            <FolderOpen className="h-3.5 w-3.5 sm:mr-1 text-indigo-500" />
            <span className="hidden sm:inline">工作区</span>
          </Button>
        )}

        <Button
          variant="outline"
          size="sm"
          onClick={onToggleDrawer}
          className={`h-8 px-2 sm:px-2.5 text-xs font-medium cursor-pointer ${
            isDrawerOpen
              ? 'bg-blue-50 dark:bg-blue-950/60 text-blue-600 dark:text-blue-400 border-blue-300 dark:border-blue-700'
              : 'text-slate-700 dark:text-slate-300'
          }`}
          title="智能体设置与资产"
        >
          <Settings className="h-3.5 w-3.5 sm:mr-1 text-slate-500" />
          <span className="hidden sm:inline">设置</span>
          {(activeBot?.guidelines_count || activeBot?.script_skills_count || activeBot?.memories_count) ? (
            <span className="ml-1 px-1.5 py-0.2 rounded-full text-[9px] bg-blue-600 text-white font-mono">
              {(activeBot?.guidelines_count || 0) + (activeBot?.script_skills_count || 0) + (activeBot?.memories_count || 0)}
            </span>
          ) : null}
        </Button>

        {/* 更多操作下拉菜单：收纳扩展、协同拓扑、历史审批与导出报告 */}
        <div className="relative" ref={moreMenuRef}>
          <Button
            variant="outline"
            size="sm"
            onClick={() => setShowMoreMenu((prev) => !prev)}
            className={`h-8 px-2 text-xs font-medium cursor-pointer ${
              showMoreMenu
                ? 'bg-slate-100 dark:bg-slate-800 text-slate-900 dark:text-slate-100'
                : 'text-slate-700 dark:text-slate-300'
            }`}
            aria-label="更多操作"
            title="更多操作（扩展、拓扑、导出报告、历史审批）"
          >
            {isExporting ? (
              <Loader2 className="h-3.5 w-3.5 text-blue-500 animate-spin" />
            ) : (
              <MoreHorizontal className="h-4 w-4" />
            )}
          </Button>

          {showMoreMenu && (
            <div className="absolute right-0 top-full mt-1.5 w-60 bg-white dark:bg-slate-900 rounded-xl border border-slate-200 dark:border-slate-800 shadow-xl p-1.5 z-50 text-xs space-y-0.5 animate-in fade-in duration-100">
              <button
                type="button"
                data-chat-width-toggle="true"
                onClick={() => {
                  setShowMoreMenu(false)
                  onToggleChatWidth()
                }}
                className="hidden lg:flex w-full items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-left cursor-pointer transition-colors"
              >
                {chatWidthMode === 'wide' ? (
                  <Minimize2 className="h-4 w-4 text-slate-500 shrink-0" />
                ) : (
                  <Maximize2 className="h-4 w-4 text-slate-500 shrink-0" />
                )}
                <span className="font-medium">
                  {chatWidthMode === 'wide' ? '切换为标准阅读宽度' : '切换为宽屏阅读模式'}
                </span>
              </button>

              <button
                type="button"
                onClick={() => {
                  setShowMoreMenu(false)
                  onOpenExtensions()
                }}
                className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-left cursor-pointer transition-colors"
              >
                <Blocks className="h-4 w-4 text-slate-500 shrink-0" />
                <div className="flex-1 min-w-0">
                  <div className="font-semibold text-slate-900 dark:text-slate-100">扩展与技能挂载</div>
                  <div className="text-[10px] text-slate-400 truncate">为当前助手开关 MCP 服务与技能包</div>
                </div>
              </button>

              {!isLightweightMode && (
                <button
                  type="button"
                  onClick={() => {
                    setShowMoreMenu(false)
                    onOpenTopology()
                  }}
                  className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-left cursor-pointer transition-colors"
                >
                  <Share2 className="h-4 w-4 text-sky-500 shrink-0" />
                  <div className="flex-1 min-w-0">
                    <div className="font-semibold text-slate-900 dark:text-slate-100">协同拓扑</div>
                    <div className="text-[10px] text-slate-400 truncate">查看多智能体协作与调度关系</div>
                  </div>
                </button>
              )}

              {!isLightweightMode && activeBotId && onOpenSubagents && (
                <button
                  type="button"
                  onClick={() => {
                    setShowMoreMenu(false)
                    onOpenSubagents()
                  }}
                  className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-left cursor-pointer transition-colors"
                >
                  <Cpu className="h-4 w-4 text-violet-500 shrink-0" />
                  <div className="flex-1 min-w-0">
                    <div className="font-semibold text-slate-900 dark:text-slate-100">后台子任务</div>
                    <div className="text-[10px] text-slate-400 truncate">查看异步子智能体进度、实时纠偏与取消</div>
                  </div>
                </button>
              )}

              {!isLightweightMode && activeBotId && (
                <button
                  type="button"
                  onClick={() => {
                    setShowMoreMenu(false)
                    onOpenApprovalHistory()
                  }}
                  className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-left cursor-pointer transition-colors"
                >
                  <Shield className="h-4 w-4 text-amber-500 shrink-0" />
                  <div className="flex-1 min-w-0">
                    <div className="font-semibold text-slate-900 dark:text-slate-100">历史审批记录</div>
                    <div className="text-[10px] text-slate-400 truncate">查看已处理的持久化高危门禁</div>
                  </div>
                </button>
              )}

              {activeBotId && (
                <button
                  type="button"
                  onClick={() => {
                    setShowMoreMenu(false)
                    onOpenHistorySearch()
                  }}
                  className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-left cursor-pointer transition-colors"
                >
                  <Search className="h-4 w-4 text-emerald-500 shrink-0" />
                  <div className="flex-1 min-w-0">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold text-slate-900 dark:text-slate-100">历史会话检索</span>
                    </div>
                    <div className="text-[10px] text-slate-400 truncate">跨话题搜索过往排障与结论</div>
                  </div>
                </button>
              )}

              {activeBotId && onOpenBranchesAndSnapshots && (
                <button
                  type="button"
                  onClick={() => {
                    setShowMoreMenu(false)
                    onOpenBranchesAndSnapshots()
                  }}
                  className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-left cursor-pointer transition-colors"
                >
                  <GitBranch className="h-4 w-4 text-indigo-500 shrink-0" />
                  <div className="flex-1 min-w-0">
                    <div className="font-semibold text-slate-900 dark:text-slate-100">会话分支与工作区快照</div>
                    <div className="text-[10px] text-slate-400 truncate">无损分叉切换对话、查看 Diff 与回退文件</div>
                  </div>
                </button>
              )}

              {activeBotId && (
                <button
                  type="button"
                  onClick={() => {
                    setShowMoreMenu(false)
                    onOpenAutomations()
                  }}
                  className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-left cursor-pointer transition-colors"
                >
                  <Clock className="h-4 w-4 text-blue-500 shrink-0" />
                  <div className="flex-1 min-w-0">
                    <div className="font-semibold text-slate-900 dark:text-slate-100">定时巡检与 Webhook</div>
                    <div className="text-[10px] text-slate-400 truncate">定时自动执行与企业 IM 推送</div>
                  </div>
                </button>
              )}

              <div className="h-px bg-slate-100 dark:bg-slate-800 my-1" />
              <div className="px-2.5 pt-1 pb-0.5 text-[10px] font-semibold text-slate-400 uppercase tracking-wider">
                导出会话报告
              </div>

              <button
                type="button"
                onClick={() => onExportChat('html')}
                disabled={isExporting}
                className="w-full flex items-center gap-2.5 px-2.5 py-1.5 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-left cursor-pointer transition-colors"
              >
                <Globe className="h-3.5 w-3.5 text-emerald-500 shrink-0" />
                <div className="flex-1 min-w-0 flex items-center justify-between">
                  <span className="font-medium">下载 HTML 报告</span>
                  <span className="text-[10px] text-emerald-600 dark:text-emerald-400 font-mono">.html</span>
                </div>
              </button>

              <button
                type="button"
                onClick={onPreviewHtml}
                className="w-full flex items-center gap-2.5 px-2.5 py-1.5 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-left cursor-pointer transition-colors"
              >
                <ExternalLink className="h-3.5 w-3.5 text-blue-500 shrink-0" />
                <span className="font-medium">新标签页预览 HTML</span>
              </button>

              <button
                type="button"
                onClick={() => onExportChat('markdown')}
                disabled={isExporting}
                className="w-full flex items-center gap-2.5 px-2.5 py-1.5 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-left cursor-pointer transition-colors"
              >
                <FileText className="h-3.5 w-3.5 text-indigo-500 shrink-0" />
                <div className="flex-1 min-w-0 flex items-center justify-between">
                  <span className="font-medium">下载 Markdown 报告</span>
                  <span className="text-[10px] text-indigo-600 dark:text-indigo-400 font-mono">.md</span>
                </div>
              </button>

              <div className="h-px bg-slate-100 dark:bg-slate-800 my-1" />
              <button
                type="button"
                disabled={isClearingHistory || isStartingNewTopic}
                onClick={() => {
                  setShowMoreMenu(false)
                  onRequestClearHistory()
                }}
                className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-rose-50 dark:hover:bg-rose-950/40 text-rose-600 dark:text-rose-400 text-left cursor-pointer transition-colors disabled:opacity-50"
              >
                <History className="h-3.5 w-3.5 shrink-0" />
                <span className="font-medium">{isClearingHistory ? '正在清空…' : '清空聊天记录'}</span>
              </button>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
