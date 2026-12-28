import type { ComponentProps } from 'react'
import { AnimatePresence, motion } from 'framer-motion'
import { Blocks, BookOpen, Brain, FileText, FolderArchive, Settings, Shield, X, Zap } from 'lucide-react'
import { AgentExtensionsTab } from './drawer/AgentExtensionsTab'
import { AgentFilesTab } from './drawer/AgentFilesTab'
import { AgentGuidelinesTab } from './drawer/AgentGuidelinesTab'
import { AgentKnowledgeTab } from './drawer/AgentKnowledgeTab'
import { AgentMemoryTab } from './drawer/AgentMemoryTab'
import type { MemoryTombstoneItem } from './drawer/types'
import { AgentPromptTab } from './drawer/AgentPromptTab'
import { AgentSkillsTab } from './drawer/AgentSkillsTab'
import type { BotSummary } from './drawer/types'
import type { MemoryConsolidationHistoryItem, MemoryConsolidationReport } from './types'

export type AgentAssetTab = 'prompt' | 'extensions' | 'guidelines' | 'skills' | 'memory' | 'files' | 'knowledge'

interface AgentAssetDrawerProps {
  isDrawerOpen: boolean
  onClose: () => void
  windowWidth: number
  activeTab: AgentAssetTab
  onSelectTab: (tab: AgentAssetTab) => void
  activeBotId: string
  activeBot: (Pick<BotSummary, 'learned_guidelines' | 'script_skills' | 'memories' | 'files_count'> & {
    visibility?: 'private' | 'public'
    owner_id?: string | null
    permissions?: { can_edit_definition?: boolean }
  }) | null
  isAdminUser: boolean
  currentIdentity: { subject: string; authMode: string }
  ownershipSubject: string
  setOwnershipSubject: (subject: string) => void
  handleTransferOwnership: () => void
  prompt: ComponentProps<typeof AgentPromptTab>
  extensions?: ComponentProps<typeof AgentExtensionsTab>
  skills: ComponentProps<typeof AgentSkillsTab>
  files: ComponentProps<typeof AgentFilesTab>
  knowledge: ComponentProps<typeof AgentKnowledgeTab>
  onBatchDeleteGuidelines?: (ids: string[]) => Promise<boolean> | void
  onBatchDeleteMemories?: (keys: string[]) => Promise<boolean> | void
  onConsolidateMemories?: (dryRun: boolean) => Promise<MemoryConsolidationReport | null>
  latestUndoableConsolidation?: MemoryConsolidationHistoryItem | null
  onUndoConsolidation?: (historyId: string) => Promise<boolean> | void
  memoryTombstones?: MemoryTombstoneItem[]
  onClearMemoryTombstone?: (key: string) => Promise<boolean> | void
}

export function AgentAssetDrawer({
  isDrawerOpen, onClose, windowWidth, activeTab, onSelectTab, activeBotId, activeBot,
  isAdminUser, currentIdentity, ownershipSubject, setOwnershipSubject, handleTransferOwnership,
  prompt, extensions, skills, files, knowledge, onBatchDeleteGuidelines, onBatchDeleteMemories,
  onConsolidateMemories, latestUndoableConsolidation = null, onUndoConsolidation,
  memoryTombstones = [], onClearMemoryTombstone,
}: AgentAssetDrawerProps) {
  const isCompact = windowWidth < 1440

  return (
    <AnimatePresence>
      {isDrawerOpen && (
        <>
          {/* 紧凑/移动端屏幕下的背景遮罩 (点击自动关闭，防止挤压会话窗口) */}
          {isCompact && (
            <motion.div
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              transition={{ duration: 0.15 }}
              onClick={() => onClose()}
              className="fixed inset-0 bg-slate-900/50 backdrop-blur-xs z-40"
            />
          )}
          <motion.aside
            initial={isCompact ? { x: '100%' } : { width: 0, opacity: 0 }}
            animate={isCompact ? { x: 0 } : { width: Math.min(640, windowWidth * 0.4), opacity: 1 }}
            exit={isCompact ? { x: '100%' } : { width: 0, opacity: 0 }}
            transition={isCompact ? { type: 'spring', damping: 25, stiffness: 250 } : { duration: 0.2 }}
            className={`${
              isCompact
                ? 'fixed inset-y-0 right-0 z-50 w-full sm:w-[580px] lg:w-[680px] max-w-[95vw] shadow-2xl'
                : 'relative z-20 shrink-0 shadow-xl'
            } border-l border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 flex flex-col h-full overflow-hidden`}
          >
            {/* 抽屉头部 */}
            <div className="p-3.5 border-b border-slate-200 dark:border-slate-800 flex items-center justify-between bg-slate-50/50 dark:bg-slate-950/50">
              <div className="flex items-center gap-2">
                <div className="w-6 h-6 rounded-lg bg-blue-500/10 flex items-center justify-center text-blue-600 dark:text-blue-400">
                  <Settings className="h-3.5 w-3.5" />
                </div>
                <div>
                  <div className="text-xs font-bold text-slate-800 dark:text-slate-100 flex items-center gap-1.5">
                    <span>智能体设置</span>
                  </div>
                  <div className="text-[10px] text-slate-400">
                    人设设定 · 准则与技能 · 记忆与知识库挂载
                  </div>
                </div>
              </div>
              <button
                onClick={() => onClose()}
                className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 p-1 rounded-md cursor-pointer text-base leading-none"
                title="关闭设置"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            {activeBot?.visibility === 'public' && (
              <p className="px-3 pt-3 text-xs text-slate-500 dark:text-slate-400">
                共享助手人设；对话、偏好记忆、技能、文件与知识库仅属于当前用户。共享准则由对应范围的管理员显式维护。
              </p>
            )}

            {isAdminUser && activeBot && activeBot.visibility !== 'public' && (
              <div className="mx-3 mt-3 rounded-lg border border-amber-200 bg-amber-50 p-2.5 dark:border-amber-800 dark:bg-amber-950/30">
                <div className="mb-1 text-[11px] font-semibold text-amber-800 dark:text-amber-300">
                  {activeBot.owner_id ? '智能体所有权重新转移' : '历史智能体所有权迁移'}
                </div>
                {activeBot.owner_id && (
                  <div className="mb-1.5 text-[11px] text-amber-700 dark:text-amber-400">
                    当前所有者：<span className="font-mono">{activeBot.owner_id}</span>
                  </div>
                )}
                <div className="mb-1.5 text-[11px] text-amber-700 dark:text-amber-400">
                  当前身份：<span className="font-mono">{currentIdentity.subject || '加载中'}</span>
                  {currentIdentity.authMode === 'local' && '。本地模式填 local；所有浏览器共享此开发身份。'}
                </div>
                <div className="flex gap-1.5">
                  <input
                    value={ownershipSubject}
                    onChange={(event) => setOwnershipSubject(event.target.value)}
                    placeholder="输入目标用户 subject"
                    className="min-w-0 flex-1 rounded-md border border-amber-200 bg-white px-2 py-1 text-[11px] dark:border-amber-700 dark:bg-slate-900"
                  />
                  <button
                    type="button"
                    onClick={() => setOwnershipSubject(currentIdentity.subject)}
                    disabled={!currentIdentity.subject}
                    className="shrink-0 rounded-md border border-amber-200 px-2 py-1 text-[11px] disabled:opacity-50 dark:border-amber-700"
                  >
                    使用当前身份
                  </button>
                  <button
                    type="button"
                    onClick={handleTransferOwnership}
                    disabled={!ownershipSubject.trim()}
                    className="rounded-md bg-amber-600 px-2 py-1 text-[11px] font-semibold text-white disabled:opacity-50"
                  >
                    {activeBot.owner_id ? '重新转移' : '转移'}
                  </button>
                </div>
              </div>
            )}

            {/* Tab 切换栏：收敛为 4 个面向任务的一级分类（保持底层 AgentAssetTab 类型 100% 兼容） */}
            {(() => {
              const isToolsGroup = activeTab === 'extensions' || activeTab === 'knowledge' || activeTab === 'skills'
              const isMemoryGroup = activeTab === 'memory' || activeTab === 'guidelines'
              const toolsCount = knowledge.knowledgeDocs.length + (activeBot?.script_skills?.length || 0)
              const memoryRulesCount = (activeBot?.memories?.length || 0) + (activeBot?.learned_guidelines?.length || 0)
              const filesCount = activeBot?.files_count ?? files.botFiles.length
              return (
                <>
                  <div className="flex items-center gap-1 overflow-x-auto border-b border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-950 p-1 text-xs [scrollbar-width:none] [-ms-overflow-style:none] [&::-webkit-scrollbar]:hidden">
                    <button
                      type="button"
                      onClick={() => onSelectTab('prompt')}
                      className={`flex-1 min-w-fit whitespace-nowrap py-1.5 px-2 rounded-lg font-medium transition-all cursor-pointer flex items-center justify-center gap-1 ${
                        activeTab === 'prompt'
                          ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-2xs font-bold'
                          : 'text-slate-500 hover:text-slate-700'
                      }`}
                    >
                      <FileText className="h-3.5 w-3.5 shrink-0" />
                      <span>设定</span>
                    </button>

                    <button
                      type="button"
                      onClick={() => {
                        if (!isToolsGroup) onSelectTab(extensions ? 'extensions' : 'knowledge')
                      }}
                      className={`flex-1 min-w-fit whitespace-nowrap py-1.5 px-2 rounded-lg font-medium transition-all cursor-pointer flex items-center justify-center gap-1 ${
                        isToolsGroup
                          ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-2xs font-bold'
                          : 'text-slate-500 hover:text-slate-700'
                      }`}
                    >
                      <Blocks className="h-3.5 w-3.5 shrink-0" />
                      <span>工具与知识{toolsCount > 0 ? ` (${toolsCount})` : ''}</span>
                    </button>

                    <button
                      type="button"
                      onClick={() => {
                        if (!isMemoryGroup) onSelectTab('memory')
                      }}
                      className={`flex-1 min-w-fit whitespace-nowrap py-1.5 px-2 rounded-lg font-medium transition-all cursor-pointer flex items-center justify-center gap-1 ${
                        isMemoryGroup
                          ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-2xs font-bold'
                          : 'text-slate-500 hover:text-slate-700'
                      }`}
                    >
                      <Brain className="h-3.5 w-3.5 shrink-0" />
                      <span>记忆与规则{memoryRulesCount > 0 ? ` (${memoryRulesCount})` : ''}</span>
                    </button>

                    <button
                      type="button"
                      onClick={() => onSelectTab('files')}
                      className={`flex-1 min-w-fit whitespace-nowrap py-1.5 px-2 rounded-lg font-medium transition-all cursor-pointer flex items-center justify-center gap-1 ${
                        activeTab === 'files'
                          ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-2xs font-bold'
                          : 'text-slate-500 hover:text-slate-700'
                      }`}
                    >
                      <FolderArchive className="h-3.5 w-3.5 shrink-0" />
                      <span>文件 ({filesCount})</span>
                    </button>
                  </div>

                  {isToolsGroup && (
                    <div className="flex items-center gap-1 border-b border-slate-100 bg-white px-3 py-1.5 text-[11px] dark:border-slate-800 dark:bg-slate-900">
                      {extensions && (
                        <button
                          type="button"
                          onClick={() => onSelectTab('extensions')}
                          className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 font-medium cursor-pointer ${
                            activeTab === 'extensions'
                              ? 'bg-blue-50 text-blue-700 dark:bg-blue-950/60 dark:text-blue-300'
                              : 'text-slate-500 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800'
                          }`}
                        >
                          <Blocks className="h-3 w-3" />
                          <span>MCP 与技能包</span>
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => onSelectTab('knowledge')}
                        className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 font-medium cursor-pointer ${
                          activeTab === 'knowledge'
                            ? 'bg-blue-50 text-blue-700 dark:bg-blue-950/60 dark:text-blue-300'
                            : 'text-slate-500 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800'
                        }`}
                      >
                        <BookOpen className="h-3 w-3" />
                        <span>知识库 ({knowledge.knowledgeDocs.length})</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => onSelectTab('skills')}
                        className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 font-medium cursor-pointer ${
                          activeTab === 'skills'
                            ? 'bg-blue-50 text-blue-700 dark:bg-blue-950/60 dark:text-blue-300'
                            : 'text-slate-500 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800'
                        }`}
                      >
                        <Zap className="h-3 w-3" />
                        <span>专属脚本 ({activeBot?.script_skills?.length || 0})</span>
                      </button>
                    </div>
                  )}

                  {isMemoryGroup && (
                    <div className="flex items-center gap-1 border-b border-slate-100 bg-white px-3 py-1.5 text-[11px] dark:border-slate-800 dark:bg-slate-900">
                      <button
                        type="button"
                        onClick={() => onSelectTab('memory')}
                        className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 font-medium cursor-pointer ${
                          activeTab === 'memory'
                            ? 'bg-blue-50 text-blue-700 dark:bg-blue-950/60 dark:text-blue-300'
                            : 'text-slate-500 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800'
                        }`}
                      >
                        <Brain className="h-3 w-3" />
                        <span>长期记忆 ({activeBot?.memories?.length || 0})</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => onSelectTab('guidelines')}
                        className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 font-medium cursor-pointer ${
                          activeTab === 'guidelines'
                            ? 'bg-blue-50 text-blue-700 dark:bg-blue-950/60 dark:text-blue-300'
                            : 'text-slate-500 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800'
                        }`}
                      >
                        <Shield className="h-3 w-3" />
                        <span>行为规则 ({activeBot?.learned_guidelines?.length || 0})</span>
                      </button>
                    </div>
                  )}
                </>
              )
            })()}

            <div className="flex-1 overflow-y-auto p-3 text-xs space-y-3">
              {activeTab === 'prompt' && <AgentPromptTab key={activeBotId} {...prompt} />}
              {activeTab === 'extensions' && extensions && <AgentExtensionsTab key={activeBotId} {...extensions} />}
              {activeTab === 'guidelines' && (
                <AgentGuidelinesTab
                  guidelines={activeBot?.learned_guidelines || []}
                  isPublicBot={activeBot?.visibility === 'public'}
                  canEdit={Boolean(activeBot?.permissions?.can_edit_definition)}
                  onDeleteGuideline={prompt.onDeleteGuideline}
                  onBatchDeleteGuidelines={onBatchDeleteGuidelines}
                />
              )}
              {activeTab === 'skills' && <AgentSkillsTab {...skills} />}
              {activeTab === 'memory' && (
                <AgentMemoryTab
                  memories={activeBot?.memories || []}
                  onDeleteMemory={prompt.onDeleteMemory}
                  onBatchDeleteMemories={onBatchDeleteMemories}
                  onConsolidateMemories={onConsolidateMemories}
                  latestUndoableConsolidation={latestUndoableConsolidation}
                  onUndoConsolidation={onUndoConsolidation}
                  tombstones={memoryTombstones}
                  onClearTombstone={onClearMemoryTombstone}
                />
              )}
              {activeTab === 'files' && <AgentFilesTab {...files} activeBotId={activeBotId} />}
              {activeTab === 'knowledge' && <AgentKnowledgeTab {...knowledge} />}
            </div>
          </motion.aside>
        </>
      )}
    </AnimatePresence>
  )
}
