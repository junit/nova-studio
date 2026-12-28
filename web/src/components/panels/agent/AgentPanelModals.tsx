import React from 'react'
import { Download, ExternalLink, Loader2, Shield, X } from 'lucide-react'
import { AuthenticatedImage } from '@/components/common/AuthenticatedImage'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { LazyBoundary, lazyComponent } from '@/components/common/LazyBoundary'
import { downloadWithAuth } from '@/lib/auth'
import { safeHttpUrl } from '@/lib/safe-url'
import { AgentAutomationDialog } from './AgentAutomationDialog'
import { AgentBranchSnapshotDialog } from './AgentBranchSnapshotDialog'
import { AgentHistorySearchDialog } from './AgentHistorySearchDialog'
import { AgentRewindDialog, type RewindDialogInitialSelection } from './AgentRewindDialog'
import { AgentSubagentsDialog } from './AgentSubagentsDialog'
import { ConsentGateCard, type ApprovalData } from './ConsentGateCard'
import type { AttachmentData, ChatMessage } from './types'

const AgentTopologyViewer = lazyComponent(() =>
  import('@/components/agent/AgentTopologyViewer').then((mod) => ({ default: mod.AgentTopologyViewer })),
)

export interface AgentPanelModalsProps {
  activeBotId: string
  activeBotName: string
  deletingScriptSkill: string | null
  deletingScriptBusy: boolean
  onCancelDeleteSkill: () => void
  onConfirmDeleteSkill: (name: string) => void
  deletingGuidelineId: string | null
  deletingMetaBusy: boolean
  onCancelDeleteGuideline: () => void
  onConfirmDeleteGuideline: (id: string) => void
  deletingMemoryKey: string | null
  onCancelDeleteMemory: () => void
  onConfirmDeleteMemory: (key: string) => void
  pendingConfirm: { title: string; description: string; confirmLabel?: string } | null
  onResolveConfirm: (confirmed: boolean) => void
  showClearHistoryConfirm: boolean
  isClearingHistory: boolean
  onCancelClearHistory: () => void
  onConfirmClearHistory: () => void
  previewImage: { url: string; name?: string } | null
  onClosePreviewImage: () => void
  showApprovalHistory: boolean
  onCloseApprovalHistory: () => void
  loadingApprovalHistory: boolean
  approvalHistory: ApprovalData[]
  showTopologyModal: boolean
  onCloseTopologyModal: () => void
  onSelectBot: (botId: string) => void
  showAutomationsDialog: boolean
  onCloseAutomationsDialog: () => void
  showHistorySearchDialog: boolean
  onCloseHistorySearchDialog: () => void
  onInsertHistoryQuote: (quoted: string) => void
  showBranchSnapshotDialog?: boolean
  branchSnapshotInitialTab?: 'workspace' | 'branches' | 'snapshots'
  onCloseBranchSnapshotDialog?: () => void
  showSubagentsDialog?: boolean
  onCloseSubagentsDialog?: () => void
  showRewindDialog?: boolean
  rewindDialogInitial?: RewindDialogInitialSelection | null
  messages?: ChatMessage[]
  hasMoreHistory?: boolean
  isRewindBusy?: boolean
  onCloseRewindDialog?: () => void
  onConfirmRewind?: (opts: {
    messageId: string
    uiMessageId: string
    restoreWorkspace: boolean
    fallbackPrompt: string
  }) => Promise<boolean>
  onConfirmSafeFork?: (opts: {
    messageId: string
    uiMessageId: string
    fallbackPrompt: string
    fallbackAttachments?: AttachmentData[]
    fallbackCommand?: NonNullable<ChatMessage['metadata']>['command']
  }) => Promise<boolean>
  onReloadHistory?: () => Promise<void> | void
  onReloadFiles?: () => Promise<void> | void
  showToast: (toast: { type: 'success' | 'error' | 'warning' | 'info'; message: string }) => void
}

export const AgentPanelModals: React.FC<AgentPanelModalsProps> = ({
  activeBotId,
  activeBotName,
  deletingScriptSkill,
  deletingScriptBusy,
  onCancelDeleteSkill,
  onConfirmDeleteSkill,
  deletingGuidelineId,
  deletingMetaBusy,
  onCancelDeleteGuideline,
  onConfirmDeleteGuideline,
  deletingMemoryKey,
  onCancelDeleteMemory,
  onConfirmDeleteMemory,
  pendingConfirm,
  onResolveConfirm,
  showClearHistoryConfirm,
  isClearingHistory,
  onCancelClearHistory,
  onConfirmClearHistory,
  previewImage,
  onClosePreviewImage,
  showApprovalHistory,
  onCloseApprovalHistory,
  loadingApprovalHistory,
  approvalHistory,
  showTopologyModal,
  onCloseTopologyModal,
  onSelectBot,
  showAutomationsDialog,
  onCloseAutomationsDialog,
  showHistorySearchDialog,
  onCloseHistorySearchDialog,
  onInsertHistoryQuote,
  showBranchSnapshotDialog = false,
  branchSnapshotInitialTab = 'workspace',
  onCloseBranchSnapshotDialog,
  showSubagentsDialog = false,
  onCloseSubagentsDialog,
  showRewindDialog = false,
  rewindDialogInitial = null,
  messages = [],
  hasMoreHistory = false,
  isRewindBusy = false,
  onCloseRewindDialog,
  onConfirmRewind,
  onConfirmSafeFork,
  onReloadHistory,
  onReloadFiles,
  showToast,
}) => {
  const safePreviewExternalUrl = previewImage ? safeHttpUrl(previewImage.url) : null

  return (
    <>
      {deletingScriptSkill && (
        <ConfirmationDialog
          title={`删除脚本技能“${deletingScriptSkill}”？`}
          description="删除当前用户在此智能体中的脚本技能及版本记录。"
          confirmLabel="删除脚本技能"
          destructive
          busy={deletingScriptBusy}
          onCancel={onCancelDeleteSkill}
          onConfirm={() => onConfirmDeleteSkill(deletingScriptSkill)}
        />
      )}
      {deletingGuidelineId && (
        <ConfirmationDialog
          title="删除行为准则？"
          description="将从当前智能体删除该条自适应准则，删除后不可恢复。"
          confirmLabel="删除准则"
          destructive
          busy={deletingMetaBusy}
          onCancel={onCancelDeleteGuideline}
          onConfirm={() => onConfirmDeleteGuideline(deletingGuidelineId)}
        />
      )}
      {deletingMemoryKey && (
        <ConfirmationDialog
          title={`删除记忆“${deletingMemoryKey}”？`}
          description="删除该条持久化键值记忆，删除后智能体将不再携带该上下文。"
          confirmLabel="删除记忆"
          destructive
          busy={deletingMetaBusy}
          onCancel={onCancelDeleteMemory}
          onConfirm={() => onConfirmDeleteMemory(deletingMemoryKey)}
        />
      )}
      {pendingConfirm && (
        <ConfirmationDialog
          title={pendingConfirm.title}
          description={pendingConfirm.description}
          confirmLabel={pendingConfirm.confirmLabel || '确认删除'}
          destructive
          onCancel={() => onResolveConfirm(false)}
          onConfirm={() => onResolveConfirm(true)}
        />
      )}
      {showClearHistoryConfirm && (
        <ConfirmationDialog
          title="清空会话历史"
          description="确定清空当前智能体的会话历史吗？记忆和技能将被保留。"
          confirmLabel="确认清空"
          destructive
          busy={isClearingHistory}
          onCancel={onCancelClearHistory}
          onConfirm={onConfirmClearHistory}
        />
      )}

      {previewImage && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/80 backdrop-blur-xs p-4 sm:p-8 animate-in fade-in duration-150 select-none"
          onClick={onClosePreviewImage}
        >
          <div
            className="relative max-w-5xl max-h-[90vh] flex flex-col items-center bg-slate-900/95 rounded-2xl border border-white/15 shadow-2xl overflow-hidden p-3.5 select-text"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="w-full flex items-center justify-between pb-2 mb-2 border-b border-white/10 text-white/90 text-xs px-2 shrink-0">
              <span className="truncate max-w-md font-medium text-slate-200" title={previewImage.name || '图片预览'}>
                {previewImage.name || '图片预览'}
              </span>
              <div className="flex items-center gap-2">
                {previewImage.url.startsWith('/api/') ? (
                  <button
                    type="button"
                    onClick={() => {
                      downloadWithAuth(previewImage.url, previewImage.name || 'image.png').catch((error) =>
                        showToast({ type: 'error', message: error?.message || '下载原图失败' }),
                      )
                    }}
                    className="p-1.5 rounded-lg bg-white/10 hover:bg-white/20 text-white transition-colors cursor-pointer"
                    title="下载原图"
                  >
                    <Download className="h-4 w-4" />
                  </button>
                ) : safePreviewExternalUrl ? (
                  <a
                    href={safePreviewExternalUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                    download={previewImage.name || 'image.png'}
                    className="p-1.5 rounded-lg bg-white/10 hover:bg-white/20 text-white transition-colors cursor-pointer"
                    title="在新标签页打开 / 下载原图"
                  >
                    <ExternalLink className="h-4 w-4" />
                  </a>
                ) : null}
                <button
                  type="button"
                  onClick={onClosePreviewImage}
                  className="p-1.5 rounded-lg bg-white/10 hover:bg-white/20 text-white transition-colors cursor-pointer"
                  title="关闭 (Esc)"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>
            <div className="flex-1 overflow-auto flex items-center justify-center max-h-[80vh] w-full p-1">
              <AuthenticatedImage
                src={previewImage.url}
                alt={previewImage.name || '预览'}
                className="max-w-full max-h-[75vh] object-contain rounded-lg shadow-md select-none"
              />
            </div>
          </div>
        </div>
      )}

      {showApprovalHistory && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/60 backdrop-blur-xs p-4"
          onClick={onCloseApprovalHistory}
        >
          <div
            className="w-full max-w-2xl bg-white dark:bg-slate-900 rounded-2xl border border-slate-200 dark:border-slate-800 p-4 sm:p-5 shadow-2xl space-y-3 max-h-[85vh] flex flex-col"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-slate-100 dark:border-slate-800 pb-3 shrink-0">
              <div className="flex items-center gap-2">
                <Shield className="h-4 w-4 text-amber-500" />
                <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">
                  历史审批记录{approvalHistory.length > 0 ? ` (${approvalHistory.length})` : ''}
                </h3>
              </div>
              <button
                type="button"
                onClick={onCloseApprovalHistory}
                className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 p-1 rounded-lg cursor-pointer"
                title="关闭 (Esc)"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="flex-1 overflow-y-auto space-y-2 pr-1">
              {loadingApprovalHistory ? (
                <div className="py-10 text-xs text-slate-400 flex items-center justify-center gap-2">
                  <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
                  <span>正在加载历史审批记录...</span>
                </div>
              ) : approvalHistory.length === 0 ? (
                <div className="py-10 text-center text-xs text-slate-400">暂无已处理的持久审批记录</div>
              ) : (
                approvalHistory.map((item) => (
                  <ConsentGateCard
                    key={`hist-${item.approval_id}`}
                    approval={item}
                    onDecide={() => {}}
                    isResolving={true}
                  />
                ))
              )}
            </div>
          </div>
        </div>
      )}

      {showTopologyModal && (
        <LazyBoundary>
          <AgentTopologyViewer
            mode="modal"
            isOpen={showTopologyModal}
            onClose={onCloseTopologyModal}
            onSelectBot={(botId) => {
              onSelectBot(botId)
              onCloseTopologyModal()
            }}
            activeBotId={activeBotId}
          />
        </LazyBoundary>
      )}

      {activeBotId && (
        <AgentAutomationDialog
          isOpen={showAutomationsDialog}
          botId={activeBotId}
          botName={activeBotName}
          onClose={onCloseAutomationsDialog}
          showToast={showToast}
        />
      )}

      {activeBotId && (
        <AgentHistorySearchDialog
          isOpen={showHistorySearchDialog}
          activeBotId={activeBotId}
          activeBotName={activeBotName}
          onClose={onCloseHistorySearchDialog}
          onInsertQuote={(snippet, hit) => {
            const label = hit.bot_name || hit.bot_id
            const quoted = `> [引用历史 · ${label}] ${snippet.replace(/\s+/g, ' ').trim()}\n\n`
            onInsertHistoryQuote(quoted)
          }}
          onSwitchBot={onSelectBot}
        />
      )}

      {activeBotId && onCloseBranchSnapshotDialog && onReloadHistory && (
        <AgentBranchSnapshotDialog
          isOpen={showBranchSnapshotDialog}
          activeBotId={activeBotId}
          activeBotName={activeBotName}
          initialTab={branchSnapshotInitialTab}
          onClose={onCloseBranchSnapshotDialog}
          onReloadHistory={onReloadHistory}
          onReloadFiles={onReloadFiles}
          showToast={showToast}
        />
      )}

      {activeBotId && onCloseSubagentsDialog && (
        <AgentSubagentsDialog
          isOpen={showSubagentsDialog}
          activeBotId={activeBotId}
          activeBotName={activeBotName}
          onClose={onCloseSubagentsDialog}
          showToast={showToast}
        />
      )}

      {activeBotId && onCloseRewindDialog && onConfirmRewind && onConfirmSafeFork && (
        <AgentRewindDialog
          isOpen={showRewindDialog}
          activeBotId={activeBotId}
          activeBotName={activeBotName}
          messages={messages}
          hasMoreHistory={hasMoreHistory}
          initialSelection={rewindDialogInitial}
          isBusy={isRewindBusy}
          onClose={onCloseRewindDialog}
          onConfirmRewind={onConfirmRewind}
          onConfirmSafeFork={onConfirmSafeFork}
        />
      )}
    </>
  )
}
