import React from 'react'
import {
  AtSign,
  Brain,
  Check,
  ChevronDown,
  Database,
  Globe,
  Loader2,
  Lock,
  Package,
  Paperclip,
  Plug,
  Send,
  ShieldCheck,
  Square,
  X,
} from 'lucide-react'
import type {
  ActiveSessionKbEntry,
  SessionSharedKbItem,
} from '@/lib/session-knowledge'
import type { AvailableChatModel } from '@/lib/model-registry'
import { ModelSelector, type ModelSelectorOption } from '@/components/common/ModelSelector'
import {
  SessionKnowledgeChips,
  SessionKnowledgePopover,
} from './SessionKnowledgeSelector'
import type { MentionExtensionItem } from './useAgentComposer'
import { AuthenticatedImage } from '@/components/common/AuthenticatedImage'
import { DEFAULT_MODEL_NAME } from '@/lib/defaults'
import type { SlashCommand } from '@/lib/slash-commands'
import { SlashCommandMenu, SlashCommandSelection } from './SlashCommandMenu'
import type { AttachmentData } from './types'
import type { BotSummary, LLMConfigData } from './drawer/types'

export interface AvailableModelProfile {
  provider: string
  provider_name: string
  model_name: string
  models: string[]
  reasoning_effort?: string
  has_api_key?: boolean
  is_default?: boolean
}

export interface AvailableModelCatalog {
  active_model_id?: string
  active_provider?: string
  active_model?: string
  active_reasoning_effort?: string
  models?: AvailableChatModel[]
  profiles: AvailableModelProfile[]
}

export interface AgentChatComposerProps {
  chatContainerWidthClass: string
  isSlashMenuOpen: boolean
  pendingQuestion: unknown
  isGenerating: boolean
  slashQuery: string | null
  filteredSlashCommands: SlashCommand[]
  selectedSlashIndex: number
  slashCommandsLoading: boolean
  slashCommandsError: string | null
  onSelectSlashCommand: (command: SlashCommand) => void
  onHoverSlashIndex: (index: number) => void
  activeSlashCommand: SlashCommand | null
  slashArguments: Record<string, Record<string, string>>
  onChangeSlashArgument: (commandId: string, name: string, value: string) => void
  onRemoveSlashCommand: () => void
  isMentionDropdownOpen: boolean
  filteredMentionBots: BotSummary[]
  filteredMentionKbs?: SessionSharedKbItem[]
  filteredMentionExtensions?: MentionExtensionItem[]
  pinnedExtensions?: MentionExtensionItem[]
  mentionDropdownRef: React.RefObject<HTMLDivElement | null>
  selectedMentionIndex: number
  onSelectMentionBot: (bot: BotSummary) => void
  onSelectMentionKb?: (kb: SessionSharedKbItem) => void
  onSelectMentionExtension?: (ext: MentionExtensionItem) => void
  onRemovePinnedExtension?: (ext: MentionExtensionItem) => void
  onHoverMentionIndex: (index: number) => void
  sessionSharedKbs?: SessionSharedKbItem[]
  activeSessionSharedKbs?: ActiveSessionKbEntry[]
  enabledPrivateDocsCount?: number
  includePrivateKb?: boolean
  hasKnowledgeOverride?: boolean
  isKnowledgePopoverOpen?: boolean
  setIsKnowledgePopoverOpen?: React.Dispatch<React.SetStateAction<boolean>>
  composerKnowledgeRef?: React.RefObject<HTMLDivElement | null>
  onToggleSessionSharedKb?: (kbId: string) => void
  onTogglePrivateKb?: () => void
  onResetSessionKnowledge?: () => void
  onClearSessionKnowledge?: () => void
  attachedFiles: AttachmentData[]
  isUploadingFile: boolean
  getAttachmentIcon: (category: string, type: string) => React.ReactNode
  onPreviewImage: (img: { url: string; name: string }) => void
  onRemoveAttachment: (index: number) => void
  activeQueuedSteers: string[]
  activeQueuedFollowUps?: string[]
  isDraggingOver: boolean
  onDragOver: (e: React.DragEvent) => void
  onDragLeave: (e: React.DragEvent) => void
  onDrop: (e: React.DragEvent) => void
  textareaRef: React.RefObject<HTMLTextAreaElement | null>
  fileInputRef: React.RefObject<HTMLInputElement | null>
  inputMessage: string
  onInputChange: (e: React.ChangeEvent<HTMLTextAreaElement>) => void
  onInputKeyDown: (e: React.KeyboardEvent<HTMLTextAreaElement>) => void
  onPaste: (e: React.ClipboardEvent<HTMLTextAreaElement>) => void
  onFileInputChange: (e: React.ChangeEvent<HTMLInputElement>) => void
  isBotBusy: boolean
  isStopping: boolean
  isClearingHistory: boolean
  isLightweightMode: boolean
  isDelegationEnabled: boolean
  activeBot: BotSummary | null
  totalApisCount: number
  onStartMention: () => void
  composerModelRef: React.RefObject<HTMLDivElement | null>
  composerReasoningRef: React.RefObject<HTMLDivElement | null>
  isModelPopoverOpen: boolean
  setIsModelPopoverOpen: React.Dispatch<React.SetStateAction<boolean>>
  isReasoningPopoverOpen: boolean
  setIsReasoningPopoverOpen: React.Dispatch<React.SetStateAction<boolean>>
  effectiveBotProvider: string
  effectiveBotModelName: string
  effectiveBotReasoning: string
  sessionModelId?: string
  sessionReasoningEffort?: string
  assistantDefaultModelLabel?: string
  assistantDefaultReasoningLabel?: string
  reasoningShortLabels: Record<string, string>
  hasExplicitModelOverride: boolean
  hasExplicitReasoningOverride: boolean
  canQuickEditModel: boolean
  availableModelCatalog: AvailableModelCatalog
  llmConfig: LLMConfigData
  onQuickUpdateModelOverride: (patch: { model_id?: string; provider?: string; model_name?: string; reasoning_effort?: string }) => void | Promise<void>
  isAdminUser: boolean
  onOpenModelSettings: () => void
  isReadOnlyMode: boolean
  readOnlyLockedByServer?: boolean
  readOnlyLockReason?: string
  onToggleReadOnlyMode: () => void
  showBrowserQuickButton?: boolean
  browserEnabled?: boolean
  hasActiveLiveBrowser?: boolean
  liveBrowserTakeover?: boolean
  browserDrawerOpen?: boolean
  isLocalBrowser?: boolean
  startingLiveBrowser?: boolean
  onToggleOrStartBrowser?: () => void
  onOpenBrowserSettings?: () => void
  submittingQuestionId: string | null
  onSubmit: () => void | Promise<void>
  onSteerSubmit: () => void
  onFollowUpSubmit?: () => void
  onStopGeneration: () => void
}

export const AgentChatComposer: React.FC<AgentChatComposerProps> = ({
  chatContainerWidthClass,
  isSlashMenuOpen,
  pendingQuestion,
  isGenerating,
  slashQuery,
  filteredSlashCommands,
  selectedSlashIndex,
  slashCommandsLoading,
  slashCommandsError,
  onSelectSlashCommand,
  onHoverSlashIndex,
  activeSlashCommand,
  slashArguments,
  onChangeSlashArgument,
  onRemoveSlashCommand,
  isMentionDropdownOpen,
  filteredMentionBots,
  filteredMentionKbs = [],
  filteredMentionExtensions = [],
  pinnedExtensions = [],
  mentionDropdownRef,
  selectedMentionIndex,
  onSelectMentionBot,
  onSelectMentionKb,
  onSelectMentionExtension,
  onRemovePinnedExtension,
  onHoverMentionIndex,
  sessionSharedKbs = [],
  activeSessionSharedKbs = [],
  enabledPrivateDocsCount = 0,
  includePrivateKb = true,
  hasKnowledgeOverride = false,
  isKnowledgePopoverOpen = false,
  setIsKnowledgePopoverOpen,
  composerKnowledgeRef,
  onToggleSessionSharedKb,
  onTogglePrivateKb,
  onResetSessionKnowledge,
  onClearSessionKnowledge,
  attachedFiles,
  isUploadingFile,
  getAttachmentIcon,
  onPreviewImage,
  onRemoveAttachment,
  activeQueuedSteers,
  activeQueuedFollowUps = [],
  isDraggingOver,
  onDragOver,
  onDragLeave,
  onDrop,
  textareaRef,
  fileInputRef,
  inputMessage,
  onInputChange,
  onInputKeyDown,
  onPaste,
  onFileInputChange,
  isBotBusy,
  isStopping,
  isClearingHistory,
  isLightweightMode,
  isDelegationEnabled,
  activeBot,
  totalApisCount,
  onStartMention,
  composerModelRef,
  composerReasoningRef,
  isModelPopoverOpen,
  setIsModelPopoverOpen,
  isReasoningPopoverOpen,
  setIsReasoningPopoverOpen,
  effectiveBotProvider,
  effectiveBotModelName,
  effectiveBotReasoning,
  sessionModelId = '',
  sessionReasoningEffort = '',
  assistantDefaultModelLabel,
  assistantDefaultReasoningLabel,
  reasoningShortLabels,
  hasExplicitModelOverride,
  hasExplicitReasoningOverride,
  canQuickEditModel,
  availableModelCatalog,
  llmConfig,
  onQuickUpdateModelOverride,
  isAdminUser,
  onOpenModelSettings,
  isReadOnlyMode,
  readOnlyLockedByServer = false,
  readOnlyLockReason = '',
  onToggleReadOnlyMode,
  showBrowserQuickButton = false,
  browserEnabled = false,
  hasActiveLiveBrowser = false,
  liveBrowserTakeover = false,
  browserDrawerOpen = false,
  isLocalBrowser = false,
  startingLiveBrowser = false,
  onToggleOrStartBrowser,
  onOpenBrowserSettings,
  submittingQuestionId,
  onSubmit,
  onSteerSubmit,
  onFollowUpSubmit,
  onStopGeneration,
}) => {
  return (
    <div className="p-4 pt-1 shrink-0 bg-transparent relative z-10">
      <div className={`${chatContainerWidthClass} mx-auto px-2 sm:px-4 relative`} data-slash-composer>
        {isSlashMenuOpen && !pendingQuestion && !isGenerating && slashQuery !== null && (
          <SlashCommandMenu
            commands={filteredSlashCommands}
            selectedIndex={selectedSlashIndex}
            loading={slashCommandsLoading}
            error={slashCommandsError}
            onSelect={onSelectSlashCommand}
            onHover={onHoverSlashIndex}
          />
        )}
        {activeSlashCommand && (
          <SlashCommandSelection
            command={activeSlashCommand}
            values={slashArguments[activeSlashCommand.id] || {}}
            onChange={(name, value) => onChangeSlashArgument(activeSlashCommand.id, name, value)}
            onRemove={onRemoveSlashCommand}
          />
        )}
        {/* @ 智能体 / 共享知识库 / MCP / 技能包 分组选择面板 */}
        {isMentionDropdownOpen && (filteredMentionBots.length > 0 || filteredMentionKbs.length > 0 || filteredMentionExtensions.length > 0) && (
          <div
            ref={mentionDropdownRef}
            className="absolute bottom-full mb-2.5 left-2 sm:left-4 w-80 max-w-[calc(100vw-32px)] bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-2xl shadow-2xl overflow-hidden z-50 p-1.5 animate-in fade-in slide-in-from-bottom-2 duration-150"
          >
            <div className="px-2.5 py-1.5 text-[10px] font-semibold text-slate-400 dark:text-slate-500 flex items-center justify-between border-b border-slate-100 dark:border-slate-800 mb-1">
              <span className="flex items-center gap-1 text-blue-600 dark:text-blue-400">
                <AtSign className="h-3 w-3" />
                <span>指定协同智能体 / 知识库 / 扩展</span>
              </span>
              <span>↑↓ 选择 · Enter 选用</span>
            </div>
            <div className="max-h-60 overflow-y-auto space-y-1">
              {filteredMentionBots.length > 0 && (
                <div className="space-y-0.5">
                  <div className="px-2 pt-1 text-[10px] font-semibold text-slate-400">协同智能体</div>
                  {filteredMentionBots.map((bot, idx) => (
                    <button
                      key={bot.id}
                      type="button"
                      onClick={() => onSelectMentionBot(bot)}
                      onMouseEnter={() => onHoverMentionIndex(idx)}
                      className={`w-full text-left px-2.5 py-2 rounded-xl flex items-center gap-2.5 transition-colors cursor-pointer ${
                        selectedMentionIndex === idx
                          ? 'bg-blue-50 dark:bg-blue-950/60 text-blue-600 dark:text-blue-400'
                          : 'hover:bg-slate-50 dark:hover:bg-slate-800/60 text-slate-700 dark:text-slate-200'
                      }`}
                    >
                      <span className="text-lg leading-none shrink-0">{bot.avatar || '🤖'}</span>
                      <div className="flex-1 min-w-0">
                        <div className="text-xs font-bold truncate flex items-center gap-1.5">
                          <span>{bot.name}</span>
                          {(bot.can_create_bots || bot.is_default) && (
                            <span className="text-[9px] px-1.5 py-0.2 rounded-full bg-amber-100 dark:bg-amber-900/40 text-amber-700 dark:text-amber-300 font-normal">
                              孵化核心
                            </span>
                          )}
                        </div>
                        <div className="text-[10px] text-slate-400 dark:text-slate-500 truncate">
                          {bot.description || '协助处理专业业务需求与自动化任务'}
                        </div>
                      </div>
                    </button>
                  ))}
                </div>
              )}

              {filteredMentionKbs.length > 0 && (
                <div className={`space-y-0.5 ${filteredMentionBots.length > 0 ? 'border-t border-slate-100 pt-1 dark:border-slate-800' : ''}`}>
                  <div className="px-2 pt-0.5 text-[10px] font-semibold text-emerald-600 dark:text-emerald-400">共享知识库（本会话选用）</div>
                  {filteredMentionKbs.map((kb, kbIdx) => {
                    const flatIdx = filteredMentionBots.length + kbIdx
                    return (
                      <button
                        key={`kb:${kb.kb_id}`}
                        type="button"
                        onClick={() => onSelectMentionKb?.(kb)}
                        onMouseEnter={() => onHoverMentionIndex(flatIdx)}
                        className={`w-full text-left px-2.5 py-1.5 rounded-xl flex items-center gap-2 transition-colors cursor-pointer ${
                          selectedMentionIndex === flatIdx
                            ? 'bg-emerald-50 dark:bg-emerald-950/50 text-emerald-700 dark:text-emerald-300'
                            : 'hover:bg-slate-50 dark:hover:bg-slate-800/60 text-slate-700 dark:text-slate-200'
                        }`}
                      >
                        <Database className="h-4 w-4 text-emerald-500 shrink-0" />
                        <div className="flex-1 min-w-0">
                          <div className="flex items-center gap-1.5 text-xs font-semibold">
                            <span className="truncate">{kb.name}</span>
                            <span className="shrink-0 text-[10px] font-normal text-slate-400">({kb.docs_count})</span>
                          </div>
                          <div className="text-[10px] text-slate-400 truncate">
                            {kb.description || '在当前会话中临时挂载此共享知识库'}
                          </div>
                        </div>
                      </button>
                    )
                  })}
                </div>
              )}

              {filteredMentionExtensions.some((e) => e.kind === 'mcp') && (
                <div className="space-y-0.5 border-t border-slate-100 pt-1 dark:border-slate-800">
                  <div className="px-2 pt-0.5 text-[10px] font-semibold text-purple-500">MCP 服务</div>
                  {filteredMentionExtensions.map((ext, rawIdx) => {
                    if (ext.kind !== 'mcp') return null
                    const flatIdx = filteredMentionBots.length + filteredMentionKbs.length + rawIdx
                    return (
                      <button
                        key={`mcp:${ext.id}`}
                        type="button"
                        onClick={() => onSelectMentionExtension?.(ext)}
                        onMouseEnter={() => onHoverMentionIndex(flatIdx)}
                        className={`w-full text-left px-2.5 py-1.5 rounded-xl flex items-center gap-2 transition-colors cursor-pointer ${
                          selectedMentionIndex === flatIdx
                            ? 'bg-purple-50 dark:bg-purple-950/50 text-purple-700 dark:text-purple-300'
                            : 'hover:bg-slate-50 dark:hover:bg-slate-800/60 text-slate-700 dark:text-slate-200'
                        }`}
                      >
                        <Plug className="h-4 w-4 text-purple-500 shrink-0" />
                        <div className="flex-1 min-w-0">
                          <div className="text-xs font-semibold truncate">{ext.name}</div>
                          <div className="text-[10px] text-slate-400 truncate">{ext.description || '本轮强制聚焦并激活此 MCP 工具'}</div>
                        </div>
                      </button>
                    )
                  })}
                </div>
              )}

              {filteredMentionExtensions.some((e) => e.kind === 'skill_package') && (
                <div className="space-y-0.5 border-t border-slate-100 pt-1 dark:border-slate-800">
                  <div className="px-2 pt-0.5 text-[10px] font-semibold text-amber-500">技能包 (SKILL.md)</div>
                  {filteredMentionExtensions.map((ext, rawIdx) => {
                    if (ext.kind !== 'skill_package') return null
                    const flatIdx = filteredMentionBots.length + filteredMentionKbs.length + rawIdx
                    return (
                      <button
                        key={`skill:${ext.id}`}
                        type="button"
                        onClick={() => onSelectMentionExtension?.(ext)}
                        onMouseEnter={() => onHoverMentionIndex(flatIdx)}
                        className={`w-full text-left px-2.5 py-1.5 rounded-xl flex items-center gap-2 transition-colors cursor-pointer ${
                          selectedMentionIndex === flatIdx
                            ? 'bg-amber-50 dark:bg-amber-950/50 text-amber-700 dark:text-amber-300'
                            : 'hover:bg-slate-50 dark:hover:bg-slate-800/60 text-slate-700 dark:text-slate-200'
                        }`}
                      >
                        <Package className="h-4 w-4 text-amber-500 shrink-0" />
                        <div className="flex-1 min-w-0">
                          <div className="text-xs font-semibold truncate">{ext.name}</div>
                          <div className="text-[10px] text-slate-400 truncate">{ext.description || '本轮优先读取并遵循该技能包'}</div>
                        </div>
                      </button>
                    )
                  })}
                </div>
              )}
            </div>
          </div>
        )}

        {/* 本会话生效的知识库（默认挂载 + 临时选用 + 专属文档） */}
        <SessionKnowledgeChips
          activeSharedKbs={activeSessionSharedKbs}
          enabledPrivateDocsCount={enabledPrivateDocsCount}
          includePrivateKb={includePrivateKb}
          hasOverride={hasKnowledgeOverride}
          disabled={isGenerating}
          onRemoveSharedKb={(kbId) => onToggleSessionSharedKb?.(kbId)}
          onDisablePrivateKb={() => onTogglePrivateKb?.()}
          onResetDefault={() => onResetSessionKnowledge?.()}
          onOpenSelector={() => {
            setIsModelPopoverOpen(false)
            setIsReasoningPopoverOpen(false)
            setIsKnowledgePopoverOpen?.(true)
          }}
        />

        {/* 本轮 @ 钉选的 MCP / 技能包标签 */}
        {pinnedExtensions.length > 0 && (
          <div className="mb-2 flex flex-wrap items-center gap-1.5 px-1">
            {pinnedExtensions.map((ext) => (
              <span
                key={`${ext.kind}:${ext.id}`}
                className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] font-medium ${
                  ext.kind === 'mcp'
                    ? 'border-purple-200 bg-purple-50 text-purple-700 dark:border-purple-800 dark:bg-purple-950/50 dark:text-purple-300'
                    : 'border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-300'
                }`}
              >
                {ext.kind === 'mcp' ? <Plug className="h-3 w-3 shrink-0" /> : <Package className="h-3 w-3 shrink-0" />}
                <span className="max-w-[160px] truncate">{ext.name}</span>
                {onRemovePinnedExtension && (
                  <button
                    type="button"
                    onClick={() => onRemovePinnedExtension(ext)}
                    className="ml-0.5 rounded-full hover:opacity-70 cursor-pointer"
                    aria-label={`移除 ${ext.name}`}
                  >
                    <X className="h-3 w-3" />
                  </button>
                )}
              </span>
            ))}
          </div>
        )}

        {/* 待发送附件展示栏 */}
        {attachedFiles.length > 0 && (
          <div className="flex flex-wrap items-center gap-2 mb-2 p-1.5 bg-slate-50 dark:bg-slate-800/60 rounded-xl border border-slate-200 dark:border-slate-700/60">
            {attachedFiles.map((att, idx) => (
              <div
                key={att.id || idx}
                className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 text-xs shadow-2xs group"
              >
                {att.data_url || (att.category === 'image' && att.url) ? (
                  <AuthenticatedImage
                    src={att.data_url || att.url}
                    alt={att.name}
                    onClick={() => onPreviewImage({ url: att.url || att.data_url || '', name: att.name })}
                    className="w-4 h-4 object-cover rounded-xs cursor-zoom-in hover:opacity-80"
                    title="点击查看原图"
                  />
                ) : (
                  getAttachmentIcon(att.category, att.type)
                )}
                <span className="max-w-[150px] truncate text-slate-700 dark:text-slate-200 font-medium" title={att.name}>
                  {att.name}
                </span>
                <span className="text-[10px] text-slate-400">
                  ({att.size_formatted || `${Math.round(att.size / 1024)} KB`})
                </span>
                <button
                  type="button"
                  onClick={() => onRemoveAttachment(idx)}
                  className="text-slate-400 hover:text-rose-500 transition-colors ml-0.5 cursor-pointer"
                  title="移除附件"
                >
                  <X className="w-3 h-3" />
                </button>
              </div>
            ))}
            {isUploadingFile && (
              <div className="flex items-center gap-1 px-2 py-1 text-xs text-blue-500 font-medium animate-pulse">
                <Loader2 className="w-3 h-3 animate-spin" />
                <span>解析上传中...</span>
              </div>
            )}
          </div>
        )}

        {(activeQueuedSteers.length > 0 || activeQueuedFollowUps.length > 0) && (
          <div className="mb-2 flex flex-wrap gap-1.5 px-1">
            {activeQueuedSteers.map((text, idx) => (
              <div
                key={`steer-${idx}-${text.slice(0, 12)}`}
                className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-blue-50 dark:bg-blue-950/60 border border-blue-200/80 dark:border-blue-800 text-[11px] text-blue-700 dark:text-blue-300 shadow-2xs"
              >
                <Loader2 className="h-3 w-3 animate-spin shrink-0" />
                <span className="font-medium shrink-0">待注入补充:</span>
                <span className="truncate max-w-[260px]" title={text}>{text}</span>
              </div>
            ))}
            {activeQueuedFollowUps.map((text, idx) => (
              <div
                key={`followup-${idx}-${text.slice(0, 12)}`}
                className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-indigo-50 dark:bg-indigo-950/60 border border-indigo-200/80 dark:border-indigo-800 text-[11px] text-indigo-700 dark:text-indigo-300 shadow-2xs"
              >
                <span className="font-medium shrink-0">排队随后执行:</span>
                <span className="truncate max-w-[260px]" title={text}>{text}</span>
              </div>
            ))}
          </div>
        )}

        <div
          onDragOver={onDragOver}
          onDragLeave={onDragLeave}
          onDrop={onDrop}
          className={`bg-white dark:bg-slate-900 rounded-2xl border px-3 pt-2.5 pb-2 shadow-sm transition-all ${
            isDraggingOver
              ? 'border-blue-500 bg-blue-50/20 dark:bg-blue-950/20 ring-2 ring-blue-500/20'
              : 'border-slate-200/90 dark:border-slate-800 hover:border-slate-300 dark:hover:border-slate-700 focus-within:border-blue-500 dark:focus-within:border-blue-500 focus-within:ring-2 focus-within:ring-blue-500/10'
          }`}
        >
          {/* 上层：全宽多行输入区 */}
          <textarea
            ref={textareaRef}
            value={inputMessage}
            onChange={onInputChange}
            onKeyDown={onInputKeyDown}
            onPaste={onPaste}
            aria-label="消息输入"
            aria-controls={isSlashMenuOpen && !pendingQuestion && !isGenerating && slashQuery !== null ? 'agent-slash-commands' : undefined}
            aria-activedescendant={isSlashMenuOpen && !pendingQuestion && !isGenerating && slashQuery !== null && filteredSlashCommands.length ? `slash-command-${selectedSlashIndex}` : undefined}
            placeholder={
              pendingQuestion
                ? '直接输入文字回复智能体的提问（Enter 发送），或在上方卡片中选择'
                : isBotBusy && !isStopping
                ? '运行中：输入补充或纠偏指令（Enter 注入当前任务），或点击右侧「停止」'
                : attachedFiles.length > 0
                ? `已附加 ${attachedFiles.length} 个文件，可直接按 Enter 发送自动解析，或补充具体分析需求...`
                : isLightweightMode
                ? `给 ${activeBot?.name || '智能体'} 发消息，支持文档附件分析、知识库检索或输入 / 选择技能... (Enter 发送)`
                : `给 ${activeBot?.name || '智能体'} 发送指令，输入 / 选择技能与 MCP 提示${isDelegationEnabled ? '、@智能体协同' : ''}，或调度 ${totalApisCount} 项接口... (Enter 发送)`
            }
            rows={2}
            className="w-full bg-transparent resize-none border-0 focus:outline-hidden text-xs text-slate-800 dark:text-slate-100 placeholder-slate-400 p-0.5 leading-relaxed max-h-[180px] overflow-y-auto"
          />

          {/* 下层：底部紧凑工具行（左侧素材图标，右侧模型/思考强度 + 发送/停止） */}
          <div className="@container mt-1.5 pt-1.5 border-t border-slate-100 dark:border-slate-800/80 flex items-center justify-between gap-1.5 sm:gap-2">
            <div className="flex items-center gap-1 min-w-0">
              {/* 文件上传触发按钮 */}
              <label
                title="上传文件 (DOCX, XLSX, CSV, TXT, PDF, 图片等)"
                className={`h-7 px-2 rounded-lg text-slate-500 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors flex items-center gap-1 text-xs shrink-0 ${
                  isUploadingFile || isGenerating ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer'
                }`}
              >
                {isUploadingFile ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin text-blue-500" />
                ) : (
                  <Paperclip className="h-3.5 w-3.5" />
                )}
                <input
                  ref={fileInputRef}
                  type="file"
                  multiple
                  onChange={onFileInputChange}
                  disabled={isUploadingFile || isGenerating}
                  className="hidden"
                  accept=".docx,.xlsx,.xls,.csv,.txt,.json,.md,.log,.pdf,image/*"
                />
              </label>

              {/* 会话内知识库动态选择器 */}
              {setIsKnowledgePopoverOpen && (
                <div className="relative shrink-0" ref={composerKnowledgeRef}>
                  <button
                    type="button"
                    data-composer-knowledge-trigger="true"
                    disabled={isGenerating}
                    onClick={() => {
                      setIsModelPopoverOpen(false)
                      setIsReasoningPopoverOpen(false)
                      setIsKnowledgePopoverOpen((prev) => !prev)
                    }}
                    title="查看已挂载知识库，或临时选用其他共享知识库"
                    className={`h-7 px-2 rounded-lg transition-colors flex items-center gap-1 text-xs cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed ${
                      hasKnowledgeOverride
                        ? 'bg-emerald-50 text-emerald-700 hover:bg-emerald-100 dark:bg-emerald-950/60 dark:text-emerald-300'
                        : activeSessionSharedKbs.length > 0 || (includePrivateKb && enabledPrivateDocsCount > 0)
                        ? 'bg-blue-50/70 text-blue-600 hover:bg-blue-100/70 dark:bg-blue-950/40 dark:text-blue-300'
                        : 'text-slate-500 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-100 dark:hover:bg-slate-800'
                    }`}
                  >
                    <Database className="h-3.5 w-3.5 shrink-0" />
                    {(() => {
                      const count = activeSessionSharedKbs.length + (includePrivateKb && enabledPrivateDocsCount > 0 ? 1 : 0)
                      return count > 0 ? (
                        <span className="text-[10px] font-semibold tabular-nums">{count}</span>
                      ) : null
                    })()}
                  </button>

                  <SessionKnowledgePopover
                    open={isKnowledgePopoverOpen}
                    onClose={() => setIsKnowledgePopoverOpen(false)}
                    allSharedKbs={sessionSharedKbs}
                    effectiveSharedKbIds={new Set(activeSessionSharedKbs.map((k) => k.kb_id))}
                    enabledPrivateDocsCount={enabledPrivateDocsCount}
                    includePrivateKb={includePrivateKb}
                    hasOverride={hasKnowledgeOverride}
                    onToggleSharedKb={(kbId) => onToggleSessionSharedKb?.(kbId)}
                    onTogglePrivateKb={() => onTogglePrivateKb?.()}
                    onResetDefault={() => onResetSessionKnowledge?.()}
                    onClearAll={() => onClearSessionKnowledge?.()}
                    onOpenKnowledgeCenter={() => {
                      if (typeof window !== 'undefined') window.location.hash = '#knowledge'
                    }}
                  />
                </div>
              )}

              {/* 快捷输入 @ 按钮（协同智能体 / 共享知识库 / 扩展） */}
              {(isDelegationEnabled || sessionSharedKbs.length > 0 || filteredMentionExtensions.length > 0) && (
                <button
                  type="button"
                  onClick={onStartMention}
                  title="提及智能体、知识库或扩展 (@)"
                  className="h-7 px-2 rounded-lg text-slate-500 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors flex items-center gap-1 text-xs cursor-pointer shrink-0"
                >
                  <AtSign className="h-3.5 w-3.5" />
                </button>
              )}

              {/* 实时浏览器极简图标开关（对齐 WeKnora BrowserSkill 输入栏体验） */}
              {showBrowserQuickButton && (
                <button
                  type="button"
                  data-composer-browser-toggle="true"
                  disabled={browserEnabled && startingLiveBrowser}
                  aria-pressed={browserEnabled ? (browserDrawerOpen || hasActiveLiveBrowser) : undefined}
                  aria-label={
                    !browserEnabled
                      ? '浏览器未开启，点击前往配置'
                      : browserDrawerOpen
                      ? isLocalBrowser
                        ? '收起本机浏览器预览'
                        : '收起实时浏览器窗口'
                      : hasActiveLiveBrowser
                      ? isLocalBrowser
                        ? '打开本机浏览器预览'
                        : '打开实时浏览器'
                      : isLocalBrowser
                      ? '打开本机 Chrome 扩展'
                      : '启动隔离浏览器'
                  }
                  title={
                    !browserEnabled
                      ? '尚未连接本机扩展或开启隔离浏览器 — 点击前往配置'
                      : startingLiveBrowser
                      ? isLocalBrowser
                        ? '正在连接本机 Chrome…'
                        : '正在启动隔离浏览器…'
                      : browserDrawerOpen
                      ? isLocalBrowser
                        ? '收起本机 Chrome 预览（扩展保持连接）'
                        : '收起实时浏览器（容器保持运行）'
                      : hasActiveLiveBrowser
                      ? liveBrowserTakeover
                        ? isLocalBrowser
                          ? '本机 Chrome 已暂停等待你操作 — 点击打开'
                          : '隔离浏览器人工操控中 — 点击打开'
                        : isLocalBrowser
                        ? '本机 Chrome 任务运行中 — 点击打开'
                        : '隔离浏览器运行中 — 点击打开'
                      : isLocalBrowser
                      ? '已连接本机 Chrome 扩展 — 点击打开预览'
                      : '启动隔离浏览器'
                  }
                  onClick={() => {
                    if (!browserEnabled) {
                      onOpenBrowserSettings?.()
                    } else {
                      onToggleOrStartBrowser?.()
                    }
                  }}
                  className={`relative h-7 px-2 rounded-lg transition-colors flex items-center justify-center cursor-pointer disabled:opacity-50 shrink-0 ${
                    !browserEnabled
                      ? 'text-slate-400 opacity-65 hover:opacity-100 hover:bg-slate-100 dark:hover:bg-slate-800'
                      : browserDrawerOpen || hasActiveLiveBrowser
                      ? 'bg-sky-50 dark:bg-sky-950/60 text-sky-600 dark:text-sky-400 hover:bg-sky-100/80 dark:hover:bg-sky-900/60'
                      : 'text-slate-500 hover:text-sky-600 dark:hover:text-sky-400 hover:bg-slate-100 dark:hover:bg-slate-800'
                  }`}
                >
                  {browserEnabled && startingLiveBrowser ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Globe className="h-3.5 w-3.5" />
                  )}
                  {browserEnabled && hasActiveLiveBrowser && !startingLiveBrowser && (
                    <span
                      className={`absolute top-1 right-1 h-1.5 w-1.5 rounded-full ${
                        liveBrowserTakeover ? 'bg-amber-500 animate-pulse' : 'bg-emerald-500'
                      }`}
                    />
                  )}
                </button>
              )}
            </div>

            {/* 右侧：模型/思考强度切换 + 发送 / 补充 / 停止主按钮 */}
            <div className="flex items-center gap-1 @[480px]:gap-1.5 shrink-0 min-w-0">
              {/* 会话内模型临时切换器（不修改智能体持久化配置） */}
              <div className="relative min-w-0" ref={composerModelRef}>
                {(() => {
                  const selectorOptions: ModelSelectorOption[] =
                    availableModelCatalog.models && availableModelCatalog.models.length > 0
                      ? availableModelCatalog.models.map((item) => ({
                          id: item.id,
                          model_name: item.model_name,
                          display_name: item.display_name,
                          channel_name: item.channel_name,
                          provider: item.provider,
                          context_window: item.context_window,
                          supports_vision: item.supports_vision,
                          supports_reasoning: item.supports_reasoning,
                          is_default: item.is_default,
                        }))
                      : availableModelCatalog.profiles.flatMap((profile) =>
                          profile.models.map((mName) => ({
                            id: `${profile.provider}::${mName}`,
                            model_name: mName,
                            channel_name: profile.provider_name,
                            provider: profile.provider,
                            is_default: Boolean(profile.is_default && mName === profile.model_name),
                          })),
                        )
                  const fallbackLabel =
                    assistantDefaultModelLabel ||
                    activeBot?.model_override?.model_name ||
                    availableModelCatalog.active_model ||
                    llmConfig.model_name ||
                    DEFAULT_MODEL_NAME
                  const currentValue = sessionModelId || ''
                  return (
                    <ModelSelector
                      variant="compact"
                      placement="top"
                      align="right"
                      className="min-w-0"
                      triggerTestId="composer-model"
                      ariaLabel="切换当前会话模型"
                      disabled={isGenerating || !canQuickEditModel}
                      value={currentValue}
                      placeholder={effectiveBotModelName}
                      emptyOptionLabel="跟随助手默认"
                      emptyOptionSubtitle={fallbackLabel}
                      highlighted={hasExplicitModelOverride}
                      headerHint="仅对当前会话生效，不会改动助手默认配置"
                      options={selectorOptions}
                      footerLabel={isAdminUser ? '管理模型库与渠道' : undefined}
                      onFooterAction={isAdminUser ? onOpenModelSettings : undefined}
                      showSearchThreshold={4}
                      onChange={(nextId) => {
                        if (!nextId) {
                          void onQuickUpdateModelOverride({ model_id: '', provider: '', model_name: '' })
                          return
                        }
                        const matched = availableModelCatalog.models?.find((m) => m.id === nextId)
                        if (matched) {
                          void onQuickUpdateModelOverride({
                            model_id: matched.id,
                            provider: matched.provider,
                            model_name: matched.model_name,
                          })
                        } else if (nextId.includes('::')) {
                          const [prov, ...rest] = nextId.split('::')
                          void onQuickUpdateModelOverride({
                            model_id: '',
                            provider: prov,
                            model_name: rest.join('::'),
                          })
                        }
                      }}
                    />
                  )
                })()}
              </div>

              {/* 会话内思考强度临时切换器 */}
              <div className="relative" ref={composerReasoningRef}>
                <button
                  type="button"
                  data-composer-reasoning-trigger="true"
                  onClick={() => {
                    setIsModelPopoverOpen(false)
                    setIsReasoningPopoverOpen((prev) => !prev)
                  }}
                  disabled={isGenerating || !canQuickEditModel}
                  title="仅对当前会话临时切换思考强度"
                  className={`h-7 px-1.5 @[480px]:px-2 rounded-lg border text-[11px] flex items-center gap-1 transition-colors cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed shrink-0 ${
                    hasExplicitReasoningOverride
                      ? 'border-indigo-200 dark:border-indigo-800 bg-indigo-50/70 dark:bg-indigo-950/50 text-indigo-700 dark:text-indigo-300'
                      : 'border-transparent hover:border-slate-200 dark:hover:border-slate-700 hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-600 dark:text-slate-300'
                  }`}
                >
                  <Brain className="h-3 w-3 shrink-0 opacity-80" />
                  <span className="hidden @[480px]:inline">
                    {reasoningShortLabels[effectiveBotReasoning] || '默认'}
                  </span>
                  <ChevronDown className="h-3 w-3 shrink-0 opacity-60" />
                </button>

                {isReasoningPopoverOpen && (
                  <div className="absolute right-0 bottom-full mb-2 w-52 rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-xl p-1.5 z-50 text-xs space-y-0.5">
                    <div className="px-2 py-1 text-[10px] font-semibold text-slate-400">当前会话思考强度</div>
                    {[
                      { value: '', label: '跟随助手默认', desc: assistantDefaultReasoningLabel || '沿用助手/系统配置' },
                      { value: 'default', label: '模型默认', desc: '由网关/模型决定' },
                      { value: 'off', label: '关闭思考', desc: '极速低耗时' },
                      { value: 'low', label: '轻度思考', desc: '简单排障推荐' },
                      { value: 'medium', label: '中度思考', desc: '平衡速度与质量' },
                      { value: 'high', label: '深度思考', desc: '复杂分析推理' },
                    ].map((opt) => {
                      const selected = (sessionReasoningEffort || '') === opt.value
                      return (
                        <button
                          key={opt.value || 'inherit'}
                          type="button"
                          disabled={!canQuickEditModel}
                          onClick={() => void onQuickUpdateModelOverride({ reasoning_effort: opt.value })}
                          className={`w-full flex items-center justify-between gap-2 px-2 py-1.5 rounded-lg text-left cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed ${
                            selected
                              ? 'bg-indigo-50 dark:bg-indigo-950/50 text-indigo-700 dark:text-indigo-300 font-medium'
                              : 'hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200'
                          }`}
                        >
                          <div className="min-w-0">
                            <div className="text-[11px]">{opt.label}</div>
                            <div className="text-[10px] text-slate-400">{opt.desc}</div>
                          </div>
                          {selected && <Check className="h-3.5 w-3.5 shrink-0 text-indigo-600 dark:text-indigo-400" />}
                        </button>
                      )
                    })}
                  </div>
                )}
              </div>

              {/* 会话内只读安全模式一键开关 */}
              <button
                type="button"
                data-composer-readonly-toggle="true"
                aria-pressed={isReadOnlyMode}
                disabled={readOnlyLockedByServer}
                onClick={onToggleReadOnlyMode}
                title={readOnlyLockedByServer
                  ? (readOnlyLockReason || '已由服务端安全策略锁定为只读模式，无法手动关闭')
                  : isReadOnlyMode
                  ? '只读安全模式已开启（已持久化到服务端）：本轮将拦截所有写云 API、工作区 Shell 与浏览器交互写操作（点击关闭）'
                  : '开启只读安全模式（持久化到服务端）：巡检期间全局禁止写操作，仅允许只读查询'}
                className={`h-7 px-1.5 @[480px]:px-2 rounded-lg border text-[11px] flex items-center gap-1 transition-colors shrink-0 ${
                  readOnlyLockedByServer ? 'cursor-not-allowed opacity-90' : 'cursor-pointer'
                } ${
                  isReadOnlyMode
                    ? 'border-emerald-300 dark:border-emerald-700 bg-emerald-50 dark:bg-emerald-950/60 text-emerald-700 dark:text-emerald-300 font-semibold'
                    : 'border-transparent hover:border-slate-200 dark:hover:border-slate-700 hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-500 dark:text-slate-400'
                }`}
              >
                {readOnlyLockedByServer
                  ? <Lock className="h-3 w-3 shrink-0" />
                  : <ShieldCheck className="h-3 w-3 shrink-0" />}
                <span className="hidden @[480px]:inline">只读</span>
              </button>

              <span className="h-3.5 w-px bg-slate-200 dark:bg-slate-700 mx-0.5 shrink-0 hidden @[480px]:inline-block" />

              {pendingQuestion && (
                <button
                  type="button"
                  onClick={() => void onSubmit()}
                  disabled={isStopping || isClearingHistory || !inputMessage.trim() || submittingQuestionId !== null}
                  title="回复智能体的提问"
                  aria-label="回复智能体的提问"
                  className="h-7.5 w-7.5 rounded-xl bg-blue-600 hover:bg-blue-500 disabled:opacity-40 disabled:cursor-not-allowed text-white flex items-center justify-center shadow-xs cursor-pointer transition-transform active:scale-95 shrink-0"
                >
                  <Send className="h-3.5 w-3.5" />
                </button>
              )}
              {isBotBusy ? (
                <div className="flex items-center gap-1 @[480px]:gap-1.5 shrink-0">
                  {!pendingQuestion && inputMessage.trim().length > 0 && !isStopping && (
                    <>
                      <button
                        type="button"
                        onClick={onSteerSubmit}
                        disabled={isClearingHistory}
                        title="注入补充或纠偏指令到当前运行任务"
                        className="h-7.5 px-2 @[480px]:px-2.5 rounded-xl bg-blue-600 hover:bg-blue-500 disabled:opacity-50 disabled:cursor-not-allowed text-white flex items-center gap-1 text-xs font-semibold shadow-xs cursor-pointer transition-colors"
                      >
                        <Send className="h-3 w-3" />
                        <span>补充</span>
                      </button>
                      {onFollowUpSubmit && (
                        <button
                          type="button"
                          onClick={onFollowUpSubmit}
                          disabled={isClearingHistory}
                          title="排队等待当前轮完成后自动接续执行，不打断进行中的工具调用"
                          className="h-7.5 px-2 @[480px]:px-2.5 rounded-xl border border-indigo-200 bg-indigo-50 hover:bg-indigo-100 disabled:opacity-50 disabled:cursor-not-allowed text-indigo-700 dark:border-indigo-800 dark:bg-indigo-950/50 dark:hover:bg-indigo-900/60 dark:text-indigo-300 flex items-center gap-1 text-xs font-semibold shadow-2xs cursor-pointer transition-colors"
                        >
                          <span>排队</span>
                        </button>
                      )}
                    </>
                  )}
                  <button
                    type="button"
                    onClick={onStopGeneration}
                    disabled={isStopping || isClearingHistory}
                    title={isStopping ? '正在停止生成' : '停止当前生成'}
                    className="h-7.5 px-2 @[480px]:px-2.5 rounded-xl bg-rose-600 hover:bg-rose-500 disabled:opacity-50 disabled:cursor-not-allowed text-white flex items-center gap-1 @[480px]:gap-1.5 text-xs font-semibold shadow-xs cursor-pointer transition-colors"
                  >
                    <Square className="h-3 w-3" />
                    <span>{isStopping ? '正在停止' : '停止'}</span>
                  </button>
                </div>
              ) : (
                <button
                  type="button"
                  onClick={() => void onSubmit()}
                  disabled={isClearingHistory || (!inputMessage.trim() && attachedFiles.length === 0)}
                  aria-label="发送消息"
                  title={
                    isClearingHistory
                      ? '正在清空对话'
                      : !inputMessage.trim() && attachedFiles.length === 0
                      ? '请输入消息或添加附件后发送'
                      : '发送消息 (Enter)'
                  }
                  className="h-7.5 w-7.5 rounded-xl bg-blue-600 hover:bg-blue-500 disabled:opacity-40 disabled:cursor-not-allowed text-white flex items-center justify-center shadow-xs cursor-pointer transition-transform active:scale-95 shrink-0"
                >
                  <Send className="h-3.5 w-3.5" />
                </button>
              )}
            </div>
          </div>
        </div>
        <div className="text-center mt-1.5 select-none">
          <span className="text-[10px] text-slate-400 dark:text-slate-500 truncate block max-w-xs sm:max-w-none mx-auto">
            {isLightweightMode
              ? '轻量对话模式 · 支持文档/图片附件、知识库检索与长期记忆 · Enter 发送 / Shift+Enter 换行'
              : '支持上传 DOCX、XLSX、CSV、TXT、PDF 与图片 · 支持 Python 脚本处理与多 Agent 协同 · Enter 发送 / Shift+Enter 换行'}
          </span>
        </div>
      </div>
    </div>
  )
}
