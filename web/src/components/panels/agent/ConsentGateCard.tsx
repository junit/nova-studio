import React, { useEffect, useRef, useState } from 'react'
import {
  ShieldAlert,
  CheckCircle2,
  XCircle,
  Clock,
  ChevronDown,
  ChevronUp,
  Copy,
  Check,
  AlertTriangle,
  Loader2,
  Monitor,
  Hand,
  Users,
  Lock,
  ExternalLink,
  Eye,
  Layers,
  MousePointerClick,
  PenLine,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { AuthenticatedImage } from '@/components/common/AuthenticatedImage'
import { copyText } from '@/lib/clipboard'

export interface ApprovalDecisionOptions {
  modifiedArgs?: Record<string, unknown>
  feedback?: string
  cancelRun?: boolean
}

export interface RiskAssessmentData {
  risk_level: 'low' | 'medium' | 'high' | 'critical' | string
  recommendation: 'auto_approve' | 'require_human' | 'deny' | string
  reason: string
  findings?: string[]
  source?: 'heuristic' | 'llm' | 'fallback' | string
  latency_ms?: number
}

export interface ApprovalData {
  approval_id: string
  checkpoint_id?: string
  boundary_kind?: string
  tool_name?: string
  arguments?: Record<string, unknown>
  editable_args?: boolean
  api_path: string
  payload?: any
  warning?: string
  target_summary?: string
  timeout_seconds?: number
  decision?: 'approve' | 'always' | 'reject' | 'cancelled' | 'timeout' | 'suspended' | 'expired' | 'failed'
  durable?: boolean
  non_blocking?: boolean
  requested_at?: number
  expires_at?: number | null
  execution_result?: { ok?: boolean; error?: string } | null
  kind?: 'mcp_oauth' | 'extension_script' | 'cloud_api' | 'browser_action' | 'browser_help' | 'browser_tab_borrow' | 'page_action' | 'batch_delegation' | 'permission_rule'
  allow_always?: boolean
  connection_id?: string
  screenshot_file?: string
  risk_level?: string
  risk_assessment?: RiskAssessmentData
  tasks?: Array<{ agent_name?: string; target_bot_id?: string; task?: string }>
}

interface ConsentGateCardProps {
  approval: ApprovalData
  activeBotId?: string
  onDecide: (
    decision: 'approve' | 'always' | 'reject',
    options?: ApprovalDecisionOptions,
  ) => void
  isResolving?: boolean
  onOpenExtensions?: (connectionId: string) => void
  onOpenLiveDesktop?: (sessionId: string) => void
}

export const ConsentGateCard: React.FC<ConsentGateCardProps> = ({
  approval,
  activeBotId,
  onDecide,
  isResolving = false,
  onOpenExtensions,
  onOpenLiveDesktop,
}) => {
  const [showPayload, setShowPayload] = useState<boolean>(false)
  const [copiedPayload, setCopiedPayload] = useState<boolean>(false)
  const [copyError, setCopyError] = useState('')
  const [isEditingArgs, setIsEditingArgs] = useState<boolean>(false)
  const [editedArgsText, setEditedArgsText] = useState<string>(() =>
    JSON.stringify(approval.arguments ?? approval.payload ?? {}, null, 2),
  )
  const [argsError, setArgsError] = useState<string>('')
  const [feedbackText, setFeedbackText] = useState<string>('')
  const copyEpoch = useRef(0)
  const copyTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const [oauthAuthorizing, setOauthAuthorizing] = useState(false)
  const [oauthError, setOauthError] = useState('')
  const [oauthFallbackUrl, setOauthFallbackUrl] = useState('')
  const [oauthNow, setOauthNow] = useState(() => Date.now())
  const oauthPollRef = useRef<number | null>(null)
  const oauthPopupRef = useRef<Window | null>(null)
  const oauthRequestedAtRef = useRef<number>(
    typeof approval.payload?.requested_at === 'number' ? approval.payload.requested_at * 1000 : Date.now(),
  )
  const pageActionMountRef = useRef<number>(Date.now())
  const [pageNow, setPageNow] = useState(() => Date.now())
  const isPendingDecision = !approval.decision || approval.decision === 'suspended'
  const isApprovedDecision = approval.decision === 'approve' || approval.decision === 'always'

  useEffect(() => {
    if (approval.kind !== 'page_action' || !isPendingDecision) return
    pageActionMountRef.current = Date.now()
    setPageNow(Date.now())
    const tick = window.setInterval(() => setPageNow(Date.now()), 500)
    return () => window.clearInterval(tick)
  }, [approval.kind, isPendingDecision, approval.approval_id])

  const stopOAuthPoll = () => {
    if (oauthPollRef.current !== null) {
      window.clearInterval(oauthPollRef.current)
      oauthPollRef.current = null
    }
  }

  useEffect(() => {
    if (approval.kind !== 'mcp_oauth' || !isPendingDecision) {
      stopOAuthPoll()
      return
    }
    const tick = window.setInterval(() => setOauthNow(Date.now()), 1000)
    return () => {
      window.clearInterval(tick)
      stopOAuthPoll()
    }
  }, [approval.kind, isPendingDecision, approval.approval_id])

  useEffect(() => {
    copyEpoch.current++
    setCopiedPayload(false); setCopyError('')
    return () => { copyEpoch.current++; clearTimeout(copyTimer.current) }
  }, [approval.approval_id, approval.payload])

  useEffect(() => {
    setIsEditingArgs(false)
    setEditedArgsText(JSON.stringify(approval.arguments ?? approval.payload ?? {}, null, 2))
    setArgsError('')
    setFeedbackText('')
  }, [approval.approval_id])

  if (approval.kind === 'extension_script') {
    return <div className="my-3 space-y-3 rounded-lg border border-slate-300 p-4 text-sm dark:border-slate-700">
      <p className="font-medium">{!isPendingDecision ? isApprovedDecision ? '已确认脚本执行' : '脚本执行已取消' : '确认运行技能脚本'}</p>
      <p className="break-all">{approval.target_summary}</p>
      {isPendingDecision && <><p className="text-slate-500">{approval.warning}</p>
        <details><summary className="cursor-pointer">脚本版本、入参与运行限制</summary><pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-all text-xs">{JSON.stringify(approval.payload, null, 2)}</pre></details>
        <div className="flex flex-wrap gap-2"><Button size="sm" disabled={isResolving} onClick={() => onDecide('approve')}>确认本次执行</Button><Button size="sm" variant="outline" disabled={isResolving} onClick={() => onDecide('reject')}>取消</Button></div>
      </>}
    </div>
  }

  if (approval.kind === 'batch_delegation') {
    const p = approval.payload && typeof approval.payload === 'object' ? approval.payload : {}
    const tasks = Array.isArray(approval.tasks)
      ? approval.tasks
      : Array.isArray(p.tasks)
        ? p.tasks
        : []
    const isApproved = isApprovedDecision
    const isCancelled = Boolean(!isPendingDecision && !isApproved)
    return (
      <div className="my-3 space-y-3 rounded-xl border border-indigo-200 dark:border-indigo-800 bg-indigo-50/50 dark:bg-indigo-950/25 p-4 text-xs shadow-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 font-semibold text-indigo-900 dark:text-indigo-200">
            <Users className="h-4 w-4 text-indigo-600 dark:text-indigo-400 shrink-0" />
            <span>
              {isApproved
                ? '已批准并发委派执行'
                : isCancelled
                  ? '已取消并发委派'
                  : '并发委派确认'}
            </span>
          </div>
          <Badge variant="outline" className="text-[10px] border-indigo-200 text-indigo-700 bg-white/80 dark:border-indigo-800 dark:text-indigo-300 dark:bg-indigo-950/50">
            {tasks.length} 个并发任务
          </Badge>
        </div>

        <div className="max-h-56 space-y-1.5 overflow-y-auto pr-1">
          {tasks.map((item: { agent_name?: string; target_bot_id?: string; task?: string }, idx: number) => (
            <div
              key={`${item.target_bot_id || item.agent_name || 'task'}-${idx}`}
              className="flex items-start gap-2 rounded-lg border border-indigo-100 dark:border-indigo-900/60 bg-white/85 dark:bg-slate-900/60 px-2.5 py-2"
            >
              <Badge variant="outline" className="shrink-0 text-[10px] border-slate-200 dark:border-slate-700 text-slate-700 dark:text-slate-200">
                {String(item.agent_name || item.target_bot_id || `子助手 ${idx + 1}`)}
              </Badge>
              <span className="text-[11px] text-slate-700 dark:text-slate-300 break-all leading-relaxed">
                {String(item.task || '')}
              </span>
            </div>
          ))}
        </div>

        {isPendingDecision && (
          <>
            {approval.warning && (
              <p className="text-[11px] text-indigo-800/90 dark:text-indigo-300/90">{approval.warning}</p>
            )}
            <div className="flex flex-wrap gap-2">
              <Button
                size="sm"
                disabled={isResolving}
                onClick={() => onDecide('approve')}
                className="h-7 text-xs bg-indigo-600 hover:bg-indigo-500 text-white cursor-pointer"
              >
                批准并发执行
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={isResolving}
                onClick={() => onDecide('reject')}
                className="h-7 text-xs cursor-pointer"
              >
                取消
              </Button>
            </div>
          </>
        )}
      </div>
    )
  }

  if (approval.kind === 'browser_help') {
    const p = approval.payload && typeof approval.payload === 'object' ? approval.payload : {}
    const shotFile = String(approval.screenshot_file || p.screenshot_file || '').trim()
    const shotUrl =
      activeBotId && shotFile
        ? `/api/agent/bots/${encodeURIComponent(activeBotId)}/files/${encodeURIComponent(shotFile)}`
        : ''
    const liveSessionId = String(p.live_session_id || '').trim()
    const isCompleted = isApprovedDecision
    const isTimeout = approval.decision === 'timeout' || approval.decision === 'expired'
    const isCancelled = Boolean(!isPendingDecision && !isCompleted && !isTimeout)
    return (
      <div className="my-3 space-y-3 rounded-xl border border-blue-200 dark:border-blue-800 bg-blue-50/50 dark:bg-blue-950/25 p-4 text-xs shadow-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 font-semibold text-blue-900 dark:text-blue-200">
            <Hand className="h-4 w-4 text-blue-600 dark:text-blue-400 shrink-0" />
            <span>
              {isCompleted
                ? '已完成人工协助，智能体已继续执行'
                : isTimeout
                  ? '等待人工协助已超时（现场已保留）'
                  : isCancelled
                    ? '已取消人工协助'
                    : '需要你协助操作浏览器'}
            </span>
          </div>
          <Badge variant="outline" className="text-[10px] border-blue-200 text-blue-700 bg-white/80 dark:border-blue-800 dark:text-blue-300 dark:bg-blue-950/50">
            人工协助
          </Badge>
        </div>

        <div className="space-y-1 text-[11px] text-slate-700 dark:text-slate-300">
          <div className="font-medium break-all">{String(p.reason || approval.target_summary || '请在浏览器中完成所需操作')}</div>
          {(p.instructions || (isPendingDecision && approval.warning)) && (
            <p className="text-slate-600 dark:text-slate-400 break-all">
              {String(p.instructions || approval.warning)}
            </p>
          )}
          {p.url && <div className="font-mono text-slate-500 break-all">URL: {String(p.url)}</div>}
        </div>

        {shotUrl && (
          <div className="overflow-hidden rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950">
            <AuthenticatedImage
              src={shotUrl}
              alt="当前浏览器页面截图"
              className="max-h-72 w-full object-contain"
            />
          </div>
        )}

        {isPendingDecision && (
          <div className="flex flex-wrap gap-2">
            {liveSessionId && onOpenLiveDesktop && (
              <Button
                size="sm"
                onClick={() => onOpenLiveDesktop(liveSessionId)}
                className="h-7 gap-1.5 text-xs bg-blue-600 hover:bg-blue-500 text-white cursor-pointer"
              >
                <Monitor className="h-3.5 w-3.5" />
                {p.browser_backend === 'local' ? '打开本机预览并切到 Chrome' : '打开实时桌面并操作'}
              </Button>
            )}
            <Button
              size="sm"
              disabled={isResolving}
              onClick={() => onDecide('approve')}
              className="h-7 text-xs bg-emerald-600 hover:bg-emerald-500 text-white cursor-pointer"
            >
              已完成，继续执行
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={isResolving}
              onClick={() => onDecide('reject')}
              className="h-7 text-xs cursor-pointer"
            >
              取消协助
            </Button>
          </div>
        )}
      </div>
    )
  }

  if (approval.kind === 'page_action') {
    const p = approval.payload && typeof approval.payload === 'object' ? approval.payload : {}
    const paType = String(p.page_action || 'read_page')
    const tabId = p.tab_id !== undefined && p.tab_id !== null ? String(p.tab_id) : ''
    const realTitle = String(p.title || approval.target_summary || '').trim()
    const realUrl = String(p.url || '').trim()
    const reason = String(p.reason || '').trim()
    const promptText = String(p.prompt || '').trim()
    const fieldsPreview: Array<{ target?: string; value?: string }> = Array.isArray(p.fields_preview)
      ? p.fields_preview
      : []
    const timeoutSec =
      typeof approval.timeout_seconds === 'number' && approval.timeout_seconds > 0
        ? approval.timeout_seconds
        : 20
    const deadlineMs =
      typeof approval.expires_at === 'number' && approval.expires_at > 0
        ? approval.expires_at * 1000
        : typeof approval.requested_at === 'number' && approval.requested_at > 0
          ? approval.requested_at * 1000 + timeoutSec * 1000
          : pageActionMountRef.current + timeoutSec * 1000
    const remainingMs = Math.max(0, deadlineMs - pageNow)
    const secondsLeft = Math.ceil(remainingMs / 1000)
    const progressPct = Math.max(0, Math.min(100, (remainingMs / (timeoutSec * 1000)) * 100))

    const ActionIcon =
      paType === 'fill_page' ? PenLine : paType === 'pick_element' ? MousePointerClick : Eye
    const pendingTitle =
      paType === 'fill_page'
        ? '请求填写当前 Chrome 页面表单'
        : paType === 'pick_element'
          ? '请求在当前 Chrome 页面点选元素'
          : '请求读取当前 Chrome 页面'
    const approveLabel =
      paType === 'fill_page'
        ? '允许填写当前页'
        : paType === 'pick_element'
          ? '前往页面点选'
          : '允许本次读取'
    const isTimeout = approval.decision === 'timeout' || approval.decision === 'expired'
    const statusText = isApprovedDecision
      ? '已允许'
      : isTimeout
        ? '已超时（未挂起，智能体继续回复）'
        : '已拒绝（智能体继续回复）'
    const badgeTone =
      secondsLeft <= 4
        ? 'border-rose-300 bg-rose-50 text-rose-700 dark:border-rose-800 dark:bg-rose-950/60 dark:text-rose-300'
        : secondsLeft <= 8
          ? 'border-amber-300 bg-amber-50 text-amber-700 dark:border-amber-800 dark:bg-amber-950/60 dark:text-amber-300'
          : 'border-sky-200 bg-sky-50 text-sky-700 dark:border-sky-800 dark:bg-sky-950/60 dark:text-sky-300'
    const barTone =
      secondsLeft <= 4 ? 'bg-rose-500' : secondsLeft <= 8 ? 'bg-amber-500' : 'bg-sky-500'

    return (
      <div className="my-3 space-y-2.5 rounded-xl border border-sky-300 dark:border-sky-800 bg-sky-50/55 dark:bg-sky-950/25 p-3.5 text-xs shadow-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 font-semibold text-sky-900 dark:text-sky-200">
            <ActionIcon className="h-4 w-4 text-sky-600 dark:text-sky-400 shrink-0" />
            <span>{isPendingDecision ? pendingTitle : `${pendingTitle} · ${statusText}`}</span>
          </div>
          {isPendingDecision && (
            <Badge variant="outline" className={`font-mono text-[10px] ${badgeTone}`}>
              非阻塞 · 剩余 {secondsLeft}s
            </Badge>
          )}
        </div>

        {isPendingDecision && (
          <div className="h-1 w-full overflow-hidden rounded-full bg-sky-100 dark:bg-sky-950/70">
            <div
              className={`h-full transition-[width] duration-300 ease-linear ${barTone}`}
              style={{ width: `${progressPct}%` }}
            />
          </div>
        )}

        <div className="space-y-1 rounded-lg border border-sky-200/70 bg-white/85 px-3 py-2 text-[11px] dark:border-sky-900/60 dark:bg-slate-900/60">
          <div className="flex flex-wrap items-center gap-2">
            {realTitle && (
              <span className="font-medium text-slate-900 dark:text-slate-100 break-all">
                {realTitle}
              </span>
            )}
            {tabId && (
              <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                Tab #{tabId}
              </span>
            )}
          </div>
          {realUrl && (
            <div className="font-mono text-slate-500 dark:text-slate-400 break-all">{realUrl}</div>
          )}
          {reason && (
            <div className="text-slate-700 dark:text-slate-300 break-all">原因：{reason}</div>
          )}
          {paType === 'fill_page' && fieldsPreview.length > 0 && (
            <ul className="mt-1 space-y-0.5 border-t border-slate-100 pt-1.5 dark:border-slate-800">
              {fieldsPreview.map((field, idx) => (
                <li key={`${field.target || 'f'}-${idx}`} className="font-mono text-[11px] text-slate-700 dark:text-slate-300 break-all">
                  <span className="text-sky-700 dark:text-sky-400">{String(field.target || '')}</span>
                  {' ← '}
                  <span>{String(field.value || '')}</span>
                </li>
              ))}
            </ul>
          )}
          {paType === 'pick_element' && promptText && (
            <div className="text-sky-700 dark:text-sky-300 break-all">点选提示：{promptText}</div>
          )}
        </div>

        {isPendingDecision && (
          <>
            {approval.warning && (
              <p className="text-[11px] text-sky-800/90 dark:text-sky-300/90">{approval.warning}</p>
            )}
            <div className="flex flex-wrap gap-2">
              <Button
                size="sm"
                disabled={isResolving}
                onClick={() => onDecide('approve')}
                className="h-7 text-xs bg-sky-600 hover:bg-sky-500 text-white cursor-pointer"
              >
                {approveLabel}
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={isResolving}
                onClick={() => onDecide('reject')}
                className="h-7 text-xs cursor-pointer"
              >
                拒绝
              </Button>
            </div>
          </>
        )}
      </div>
    )
  }

  if (approval.kind === 'browser_tab_borrow') {
    const p = approval.payload && typeof approval.payload === 'object' ? approval.payload : {}
    const tabId = p.tab_id !== undefined && p.tab_id !== null ? String(p.tab_id) : ''
    const realTitle = String(p.title || approval.target_summary || '').trim()
    const realUrl = String(p.url || '').trim()
    const reason = String(p.reason || '').trim()
    const isApproved = isApprovedDecision
    const isRejected = Boolean(!isPendingDecision && !isApproved)
    return (
      <div className="my-3 space-y-3 rounded-xl border border-violet-300 dark:border-violet-800 bg-violet-50/55 dark:bg-violet-950/25 p-4 text-xs shadow-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 font-semibold text-violet-900 dark:text-violet-200">
            <Layers className="h-4 w-4 text-violet-600 dark:text-violet-400 shrink-0" />
            <span>
              {isApproved
                ? '已允许借用本机 Chrome 标签页'
                : isRejected
                  ? '已拒绝借用本机 Chrome 标签页'
                  : '申请临时借用本机 Chrome 标签页'}
            </span>
          </div>
          {tabId && (
            <Badge variant="outline" className="font-mono text-[10px] border-violet-200 text-violet-700 bg-white/80 dark:border-violet-800 dark:text-violet-300 dark:bg-violet-950/50">
              Tab #{tabId}
            </Badge>
          )}
        </div>

        <div className="space-y-1.5 rounded-lg border border-violet-200/70 bg-white/85 px-3 py-2 text-[11px] dark:border-violet-900/60 dark:bg-slate-900/60">
          {realTitle && (
            <div className="font-medium text-slate-900 dark:text-slate-100 break-all">
              {realTitle}
            </div>
          )}
          {realUrl && (
            <div className="font-mono text-slate-600 dark:text-slate-300 break-all">
              {realUrl}
            </div>
          )}
          {reason && (
            <div className="text-slate-600 dark:text-slate-400 break-all">
              借用原因：{reason}
            </div>
          )}
        </div>

        {isPendingDecision && (
          <>
            <p className="text-[11px] text-violet-800/90 dark:text-violet-300/90">
              安全承诺：AI 仅临时接入该标签页协助当前任务；点击「归还」、停止任务或断开连接时绝不会关闭你的原标签页，仅解除控制。
            </p>
            <div className="flex flex-wrap gap-2">
              <Button
                size="sm"
                disabled={isResolving}
                onClick={() => onDecide('approve')}
                className="h-7 text-xs bg-violet-600 hover:bg-violet-500 text-white cursor-pointer"
              >
                允许借用该标签页
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={isResolving}
                onClick={() => onDecide('reject')}
                className="h-7 text-xs cursor-pointer"
              >
                拒绝
              </Button>
            </div>
          </>
        )}
      </div>
    )
  }

  if (approval.kind === 'browser_action') {
    const p = approval.payload && typeof approval.payload === 'object' ? approval.payload : {}
    const shotFile = String(approval.screenshot_file || p.screenshot_file || '').trim()
    const shotUrl =
      activeBotId && shotFile
        ? `/api/agent/bots/${encodeURIComponent(activeBotId)}/files/${encodeURIComponent(shotFile)}`
        : ''
    const isApproved = isApprovedDecision
    const isRejected = approval.decision === 'reject' || approval.decision === 'cancelled' || approval.decision === 'timeout' || approval.decision === 'expired'
    return (
      <div className="my-3 space-y-3 rounded-xl border border-amber-300 dark:border-amber-800 bg-amber-50/50 dark:bg-amber-950/25 p-4 text-xs shadow-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 font-semibold text-amber-900 dark:text-amber-200">
            <ShieldAlert className="h-4 w-4 text-amber-600 dark:text-amber-400 shrink-0" />
            <span>
              {isApproved
                ? '已批准浏览器敏感操作'
                : isRejected
                  ? '已拒绝浏览器敏感操作'
                  : '确认浏览器敏感操作'}
            </span>
          </div>
          {approval.risk_level && (
            <Badge variant="outline" className="text-[10px] border-rose-300 text-rose-700 bg-rose-50 dark:border-rose-800 dark:text-rose-300 dark:bg-rose-950/50">
              {approval.risk_level === 'high_risk' ? '高危操作' : '写操作'}
            </Badge>
          )}
        </div>
        <div className="space-y-1 text-[11px] text-slate-700 dark:text-slate-300">
          <div className="font-medium break-all">{approval.target_summary || approval.api_path}</div>
          {p.url && <div className="font-mono text-slate-500 break-all">URL: {String(p.url)}</div>}
          {(p.target_ref || p.target_role || p.target_text) && (
            <div className="font-mono text-slate-500">
              目标: [{String(p.target_ref || '-')}] &lt;{String(p.target_role || '-')}&gt; {String(p.target_text || '')}
            </div>
          )}
          {p.text_preview && (
            <div className="rounded bg-white/80 dark:bg-slate-900/70 px-2 py-1 font-mono text-slate-700 dark:text-slate-200 break-all">
              输入内容预览：{String(p.text_preview)}
            </div>
          )}
        </div>
        {shotUrl && (
          <div className="overflow-hidden rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950">
            <AuthenticatedImage
              src={shotUrl}
              alt="待审批目标元素高亮截图"
              className="max-h-72 w-full object-contain"
            />
          </div>
        )}
        {isPendingDecision && (
          <>
            {approval.warning && <p className="text-[11px] text-amber-800/90 dark:text-amber-300/90">{approval.warning}</p>}
            <div className="flex flex-wrap gap-2">
              <Button size="sm" disabled={isResolving} onClick={() => onDecide('approve')} className="h-7 text-xs bg-blue-600 hover:bg-blue-700 text-white cursor-pointer">
                确认执行
              </Button>
              <Button size="sm" variant="outline" disabled={isResolving} onClick={() => onDecide('reject')} className="h-7 text-xs cursor-pointer">
                拒绝
              </Button>
            </div>
          </>
        )}
      </div>
    )
  }

  if (approval.kind === 'mcp_oauth') {
    const connId = String(approval.connection_id || '').trim()
    const isSharedTemplate = approval.payload?.visibility === 'shared'
    const authType = String(approval.payload?.auth_type || '')
    const canPopupAuthorize = Boolean(connId) && !isSharedTemplate && (!authType || authType === 'oauth')
    const timeoutSec = typeof approval.timeout_seconds === 'number' && approval.timeout_seconds > 0 ? approval.timeout_seconds : 300
    const deadlineMs = oauthRequestedAtRef.current + timeoutSec * 1000
    const secondsLeft = Math.max(0, Math.floor((deadlineMs - oauthNow) / 1000))
    const timerTone = secondsLeft <= 30 ? 'text-rose-600 dark:text-rose-400' : secondsLeft <= 120 ? 'text-amber-600 dark:text-amber-400' : 'text-slate-500 dark:text-slate-400'
    const formatTimer = (s: number) => (s < 60 ? `${s} 秒` : `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`)

    const startPopupOAuth = async () => {
      if (!connId || oauthAuthorizing || !isPendingDecision) return
      setOauthAuthorizing(true)
      setOauthError('')
      setOauthFallbackUrl('')
      stopOAuthPoll()
      try {
        const res = await fetch(`/api/extensions/mcp/${encodeURIComponent(connId)}/oauth/authorize`, {
          method: 'POST',
          cache: 'no-store',
        })
        const data = await res.json().catch(() => ({}))
        if (!res.ok) {
          const msg = typeof data?.detail === 'string' ? data.detail : data?.detail?.message || `发起授权失败（HTTP ${res.status}）`
          setOauthError(msg)
          setOauthAuthorizing(false)
          return
        }
        if (data?.authorized) {
          setOauthAuthorizing(false)
          void fetch(`/api/extensions/mcp/${encodeURIComponent(connId)}/catalog/refresh`, { method: 'POST' }).catch(() => undefined)
          onDecide('approve')
          return
        }
        const authUrl = String(data?.authorization_url || '')
        if (!authUrl) {
          setOauthError('未返回有效授权地址，请打开扩展设置重试。')
          setOauthAuthorizing(false)
          return
        }
        setOauthFallbackUrl(authUrl)
        const left = Math.max(0, Math.round(window.screenX + (window.outerWidth - 600) / 2))
        const top = Math.max(0, Math.round(window.screenY + (window.outerHeight - 720) / 2))
        const popup = window.open(authUrl, 'nova_mcp_oauth', `width=600,height=720,left=${left},top=${top},resizable=yes,scrollbars=yes`)
        oauthPopupRef.current = popup
        const startedAt = Date.now()
        const checkAuthorized = async (): Promise<boolean> => {
          try {
            const stRes = await fetch(`/api/extensions/mcp/${encodeURIComponent(connId)}/oauth/status`, { cache: 'no-store' })
            if (!stRes.ok) return false
            const st = await stRes.json().catch(() => ({}))
            return Boolean(st?.authorized)
          } catch {
            return false
          }
        }
        oauthPollRef.current = window.setInterval(() => {
          void (async () => {
            const ok = await checkAuthorized()
            if (ok) {
              stopOAuthPoll()
              try { oauthPopupRef.current?.close() } catch { /* ignore cross-origin close errors */ }
              oauthPopupRef.current = null
              setOauthFallbackUrl('')
              setOauthAuthorizing(false)
              try {
                await fetch(`/api/extensions/mcp/${encodeURIComponent(connId)}/catalog/refresh`, { method: 'POST' })
              } catch { /* non-blocking */ }
              onDecide('approve')
              return
            }
            const expired = Date.now() - startedAt > timeoutSec * 1000
            const closed = Boolean(oauthPopupRef.current?.closed)
            if (closed || expired) {
              stopOAuthPoll()
              setOauthAuthorizing(false)
              if (closed) {
                const finalOk = await checkAuthorized()
                if (finalOk) {
                  setOauthFallbackUrl('')
                  onDecide('approve')
                }
              }
            }
          })()
        }, 1500)
      } catch (err: any) {
        setOauthError(String(err?.message || err))
        setOauthAuthorizing(false)
      }
    }

    const decidedOk = isApprovedDecision
    return (
      <div className="my-3 space-y-3 rounded-xl border border-blue-200 bg-blue-50/40 p-4 text-xs shadow-xs dark:border-blue-800/80 dark:bg-blue-950/25">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 font-semibold text-slate-900 dark:text-slate-100">
            <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-blue-100 text-blue-600 dark:bg-blue-900/60 dark:text-blue-300">
              {decidedOk ? <CheckCircle2 className="h-4 w-4 text-emerald-600 dark:text-emerald-400" /> : <Lock className="h-4 w-4" />}
            </span>
            <span>
              {!isPendingDecision
                ? decidedOk
                  ? `${approval.target_summary || 'MCP 连接'}已授权，继续执行`
                  : `${approval.target_summary || 'MCP 连接'}授权已取消`
                : `${approval.target_summary || 'MCP 连接'}需要个人授权`}
            </span>
          </div>
          {isPendingDecision && (
            <span className={`font-mono text-[11px] tabular-nums ${timerTone}`}>
              剩余 {formatTimer(secondsLeft)}
            </span>
          )}
        </div>
        {isPendingDecision && (
          <>
            <p className="leading-5 text-slate-600 dark:text-slate-300">
              {approval.warning || '请在授权窗口完成第三方登录授权，成功后将自动关闭弹窗并继续当前对话。'}
            </p>
            {oauthError && (
              <p role="alert" className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-[11px] text-rose-700 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-300">
                {oauthError}
              </p>
            )}
            {oauthFallbackUrl && (
              <p className="flex items-center gap-1.5 rounded-lg border border-blue-200 bg-white px-3 py-2 text-[11px] text-blue-700 dark:border-blue-800 dark:bg-slate-900 dark:text-blue-300">
                <ExternalLink className="h-3.5 w-3.5 shrink-0" />
                <span>
                  正在等待授权完成…如弹窗未出现，请{' '}
                  <a href={oauthFallbackUrl} target="_blank" rel="noopener noreferrer" className="font-semibold underline">
                    点击此处打开授权页
                  </a>
                </span>
              </p>
            )}
            <div className="flex flex-wrap items-center gap-2">
              {canPopupAuthorize && (
                <Button
                  size="sm"
                  disabled={isResolving || oauthAuthorizing}
                  onClick={() => void startPopupOAuth()}
                  className="h-8 gap-1.5 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
                >
                  {oauthAuthorizing && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                  {oauthAuthorizing ? '等待授权完成…' : '立即前往授权'}
                </Button>
              )}
              <Button size="sm" variant="outline" disabled={isResolving} onClick={() => onOpenExtensions?.(connId)} className="h-8 text-xs cursor-pointer">
                打开扩展设置
              </Button>
              <Button size="sm" variant="outline" disabled={isResolving} onClick={() => onDecide('approve')} className="h-8 text-xs cursor-pointer">
                已授权，继续
              </Button>
              <Button size="sm" variant="ghost" disabled={isResolving} onClick={() => { stopOAuthPoll(); onDecide('reject') }} className="h-8 text-xs cursor-pointer">
                取消
              </Button>
            </div>
          </>
        )}
      </div>
    )
  }

  const payloadString = approval.payload
    ? typeof approval.payload === 'string'
      ? approval.payload
      : JSON.stringify(approval.payload, null, 2)
    : '{}'

  const handleCopyPayload = async () => {
    const at = copyEpoch.current
    clearTimeout(copyTimer.current)
    setCopiedPayload(false); setCopyError('')
    const ok = await copyText(payloadString)
    if (at !== copyEpoch.current) return
    if (ok) {
      setCopiedPayload(true)
      copyTimer.current = setTimeout(() => setCopiedPayload(false), 2000)
    } else {
      setCopyError('复制失败，请检查剪贴板权限后重试')
    }
  }

  // 1. 已授权决议状态
  if (approval.decision === 'approve' || approval.decision === 'always') {
    const isAlways = approval.decision === 'always'
    return (
      <div className="w-full my-2.5 p-3.5 rounded-2xl border border-emerald-300 dark:border-emerald-800 bg-emerald-50/60 dark:bg-emerald-950/30 text-xs shadow-xs space-y-2">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2 text-emerald-800 dark:text-emerald-300 font-semibold">
            <CheckCircle2 className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />
            <span>{isAlways ? '已始终允许并记住授权规则' : '高危操作已授权执行'}</span>
          </div>
          <Badge className="bg-emerald-100 text-emerald-800 dark:bg-emerald-900/80 dark:text-emerald-200 border-emerald-300 text-[10px]">
            {isAlways ? '已始终允许 (Always)' : '已批准 (Approved)'}
          </Badge>
        </div>
        <div className="text-[11px] text-emerald-700 dark:text-emerald-300/80 font-mono">
          API: {approval.api_path} · 目标: {approval.target_summary || '全部指定目标'}
        </div>
      </div>
    )
  }

  // 2. 已拒绝 / 已取消决议状态
  if (approval.decision === 'reject' || approval.decision === 'cancelled') {
    const isCancelled = approval.decision === 'cancelled'
    return (
      <div className="w-full my-2.5 p-3.5 rounded-2xl border border-rose-300 dark:border-rose-800 bg-rose-50/60 dark:bg-rose-950/30 text-xs shadow-xs space-y-2">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2 text-rose-800 dark:text-rose-300 font-semibold">
            <XCircle className="h-4 w-4 text-rose-600 dark:text-rose-400" />
            <span>{isCancelled ? '高危操作已拒绝并终止任务' : '高危操作已被人工安全拦截'}</span>
          </div>
          <Badge className="bg-rose-100 text-rose-800 dark:bg-rose-900/80 dark:text-rose-200 border-rose-300 text-[10px]">
            {isCancelled ? '已取消 (Cancelled)' : '已拒绝 (Rejected)'}
          </Badge>
        </div>
        <div className="text-[11px] text-rose-700 dark:text-rose-300/80 font-mono">
          API: {approval.api_path} · {isCancelled ? '操作与当前任务已安全终止' : '操作已安全取消，未对目标业务发起破坏性变更'}
        </div>
      </div>
    )
  }

  // 3. 超时状态 / 过期状态
  if (approval.decision === 'timeout' || approval.decision === 'expired' || approval.decision === 'failed') {
    const isExpired = approval.decision === 'expired'
    const isFailed = approval.decision === 'failed'
    const errText = approval.execution_result?.error
    return (
      <div className="w-full my-2.5 p-3.5 rounded-2xl border border-slate-300 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 text-xs shadow-xs space-y-2">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2 text-slate-700 dark:text-slate-300 font-semibold">
            {isFailed ? (
              <XCircle className="h-4 w-4 text-rose-500" />
            ) : (
              <Clock className="h-4 w-4 text-slate-500" />
            )}
            <span>
              {isFailed
                ? '已批准的持久化操作执行失败或中断'
                : isExpired
                  ? '持久审批单已过期失效'
                  : '高危操作授权超时'}
            </span>
          </div>
          <Badge variant="outline" className="text-[10px]">
            {isFailed ? '执行失败 (Failed)' : isExpired ? '已过期 (Expired)' : '超时自动拦截 (Timed Out)'}
          </Badge>
        </div>
        <div className="text-[11px] text-slate-500 font-mono">
          API: {approval.api_path} ·{' '}
          {isFailed
            ? errText || '操作执行异常或因服务重启中断，请核查后按需重新发起'
            : isExpired
              ? '超过有效期未人工授权，已自动失效'
              : '未及时人工授权，已取消执行'}
        </div>
      </div>
    )
  }

  // 4. 挂起等待人工授权确认 (Pending Approval 或已转为持久挂起 Suspended)
  const isSuspended = approval.decision === 'suspended'
  const expiryText = isSuspended
    ? approval.expires_at
      ? `有效期至 ${new Date(approval.expires_at * 1000).toLocaleString()}`
      : '持久化挂起 · 永不过期'
    : approval.durable
      ? '短等内原地继续 · 超时后自动转为持久审批单'
      : '挂起等待人工授权'

  const handleApproveWithOptionalArgs = (decision: 'approve' | 'always') => {
    if (approval.editable_args && isEditingArgs) {
      try {
        const parsed = JSON.parse(editedArgsText || '{}')
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          setArgsError('修改后的参数必须是合法的 JSON 对象（例如 {"key": "value"}）')
          return
        }
        setArgsError('')
        onDecide(decision, { modifiedArgs: parsed as Record<string, unknown> })
        return
      } catch (err: any) {
        setArgsError(`JSON 解析失败：${String(err?.message || err)}`)
        return
      }
    }
    onDecide(decision)
  }

  return (
    <div className="w-full my-3 p-4 rounded-2xl border-2 border-amber-400/90 dark:border-amber-500/80 bg-gradient-to-b from-amber-50/80 to-amber-100/40 dark:from-amber-950/40 dark:to-slate-900/90 shadow-xl space-y-3.5 relative overflow-hidden animate-in fade-in zoom-in-95 duration-200">
      {/* 顶部标题与门禁脉冲指示器 */}
      <div className="flex items-center justify-between border-b border-amber-200/80 dark:border-amber-800/80 pb-2.5">
        <div className="flex items-center gap-2.5">
          <div className="w-8 h-8 rounded-xl bg-amber-500/20 text-amber-600 dark:text-amber-400 flex items-center justify-center shrink-0">
            <ShieldAlert className="h-5 w-5 animate-bounce" />
          </div>
          <div>
            <div className="text-xs font-bold text-amber-900 dark:text-amber-200 flex items-center gap-2">
              <span>⚠️ 高危操作人机协同安全门禁 (Consent Gate)</span>
            </div>
            <div className="text-[10px] text-amber-700 dark:text-amber-400/90">
              {isSuspended
                ? '已保存为持久化审批单并释放执行线程；随时点击批准后将自动执行并唤醒智能体续跑'
                : '沙箱拦截到不可逆破坏性接口调用，等待您的授权确认'}
              {expiryText ? ` · ${expiryText}` : ''}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          <span className="relative flex h-2.5 w-2.5">
            <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-amber-400 opacity-75" />
            <span className="relative inline-flex rounded-full h-2.5 w-2.5 bg-amber-500" />
          </span>
          <Badge className="bg-amber-500/20 text-amber-800 dark:text-amber-200 border-amber-300 dark:border-amber-700 text-[10px] font-semibold">
            {isSuspended ? '持久待审批 (可随时唤醒)' : '等待人工授权'}
          </Badge>
        </div>
      </div>

      {/* 危险调用摘要与影响目标 */}
      <div className="space-y-2 text-xs">
        <div className="p-3 rounded-xl bg-white/90 dark:bg-slate-950/80 border border-amber-200/60 dark:border-amber-900/60 space-y-1.5">
          <div className="flex items-start gap-2">
            <span className="text-slate-500 dark:text-slate-400 shrink-0 font-medium">请求接口:</span>
            <code className="text-rose-600 dark:text-rose-400 font-mono font-bold bg-rose-50 dark:bg-rose-950/60 px-1.5 py-0.5 rounded border border-rose-200 dark:border-rose-900/80 break-all text-[11px]">
              {approval.api_path}
            </code>
          </div>

          <div className="flex items-start gap-2">
            <span className="text-slate-500 dark:text-slate-400 shrink-0 font-medium">影响目标:</span>
            <span className="text-slate-900 dark:text-slate-100 font-semibold break-all">
              {approval.target_summary || '未明确目标'}
            </span>
          </div>

          {approval.warning && (
            <div className="flex items-center gap-1.5 text-amber-700 dark:text-amber-300 text-[11px] pt-0.5">
              <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-500" />
              <span>{approval.warning}</span>
            </div>
          )}

          {approval.risk_assessment && (() => {
            const ra = approval.risk_assessment
            const levelMeta: Record<string, { label: string; cls: string }> = {
              low: {
                label: '低风险',
                cls: 'border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-300',
              },
              medium: {
                label: '中风险',
                cls: 'border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300',
              },
              high: {
                label: '高风险',
                cls: 'border-orange-300 bg-orange-50 text-orange-800 dark:border-orange-800 dark:bg-orange-950/40 dark:text-orange-300',
              },
              critical: {
                label: '极高风险',
                cls: 'border-rose-300 bg-rose-50 text-rose-700 dark:border-rose-800 dark:bg-rose-950/50 dark:text-rose-300',
              },
            }
            const sourceLabel =
              ra.source === 'heuristic'
                ? '规则快筛'
                : ra.source === 'llm'
                ? '模型预审'
                : '兜底转人工'
            const meta = levelMeta[String(ra.risk_level || '').toLowerCase()] || levelMeta.medium
            const findings = Array.isArray(ra.findings) ? ra.findings.filter(Boolean) : []
            return (
              <div
                data-testid="approval-risk-assessment"
                className="mt-1.5 rounded-lg border border-slate-200/80 bg-slate-50/80 p-2.5 space-y-1 text-[11px] dark:border-slate-800 dark:bg-slate-900/60"
              >
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="font-semibold text-slate-700 dark:text-slate-200">智能风险预审</span>
                  <span className={`inline-flex items-center rounded border px-1.5 py-0.5 text-[10px] font-semibold ${meta.cls}`}>
                    {meta.label}
                  </span>
                  <span className="rounded bg-slate-200/70 px-1.5 py-0.5 text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                    {sourceLabel}
                  </span>
                  {typeof ra.latency_ms === 'number' && ra.latency_ms > 0 && (
                    <span className="text-[10px] text-slate-400 font-mono">{ra.latency_ms}ms</span>
                  )}
                </div>
                {ra.reason && (
                  <p className="text-slate-700 dark:text-slate-300 leading-relaxed">{ra.reason}</p>
                )}
                {findings.length > 0 && (
                  <ul className="list-disc pl-4 space-y-0.5 text-slate-600 dark:text-slate-400">
                    {findings.map((item, idx) => (
                      <li key={idx}>{item}</li>
                    ))}
                  </ul>
                )}
              </div>
            )
          })()}
        </div>

        {/* 可折叠请求 Payload JSON 检视与改参区 */}
        <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white/60 dark:bg-slate-950/50 overflow-hidden">
          <div className="flex items-center justify-between px-3 py-2 text-[11px] text-slate-600 dark:text-slate-400 hover:bg-slate-100/60 dark:hover:bg-slate-900/60 transition-colors">
            <button
              type="button"
              onClick={() => setShowPayload(!showPayload)}
              className="flex flex-1 items-center gap-1.5 text-left font-medium cursor-pointer select-none"
            >
              <span>查看待发送的 API 请求参数 (JSON Payload)</span>
              {showPayload ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
            </button>
            {approval.editable_args && (
              <button
                type="button"
                disabled={isResolving}
                onClick={() => {
                  const next = !isEditingArgs
                  setIsEditingArgs(next)
                  setArgsError('')
                  if (next) {
                    setShowPayload(true)
                  } else {
                    setEditedArgsText(JSON.stringify(approval.arguments ?? approval.payload ?? {}, null, 2))
                  }
                }}
                className="ml-2 shrink-0 rounded px-2 py-0.5 text-[11px] font-medium text-blue-600 hover:bg-blue-50 dark:text-blue-400 dark:hover:bg-blue-950/50 cursor-pointer"
              >
                {isEditingArgs ? '取消编辑' : '编辑参数'}
              </button>
            )}
          </div>

          {showPayload && (
            <div className="p-2.5 border-t border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-950 text-[11px] font-mono relative">
              {isEditingArgs && approval.editable_args ? (
                <div className="space-y-1.5">
                  <textarea
                    value={editedArgsText}
                    onChange={(e) => {
                      setEditedArgsText(e.target.value)
                      if (argsError) setArgsError('')
                    }}
                    rows={6}
                    disabled={isResolving}
                    aria-label="编辑待执行工具参数 JSON"
                    className="w-full rounded-lg border border-blue-300 dark:border-blue-700 bg-white dark:bg-slate-900 p-2 font-mono text-[11px] text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/40"
                  />
                  {argsError && (
                    <p role="alert" className="text-[11px] font-sans text-rose-600 dark:text-rose-400">
                      {argsError}
                    </p>
                  )}
                </div>
              ) : (
                <>
                  <button
                    type="button"
                    onClick={handleCopyPayload}
                    className="absolute top-2 right-2 p-1 rounded-md bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 text-slate-500 hover:text-slate-800 dark:hover:text-slate-200 transition-colors cursor-pointer shadow-2xs"
                    title="复制参数 JSON"
                  >
                    {copiedPayload ? <Check className="h-3.5 w-3.5 text-emerald-500" /> : <Copy className="h-3.5 w-3.5" />}
                  </button>
                  <pre className="max-h-48 overflow-auto text-slate-800 dark:text-slate-200 leading-relaxed">
                    {payloadString}
                  </pre>
                  {copyError && <p role="status" className="mt-2 text-xs text-amber-700 dark:text-amber-300">{copyError}</p>}
                </>
              )}
            </div>
          )}
        </div>

        {/* 可选拒绝反馈输入框 */}
        <input
          type="text"
          value={feedbackText}
          onChange={(e) => setFeedbackText(e.target.value)}
          disabled={isResolving}
          placeholder="拒绝原因或纠偏提示（可选，提交后将反馈给智能体调整方案）"
          aria-label="拒绝原因或纠偏提示"
          className="w-full rounded-lg border border-amber-200/80 dark:border-slate-700 bg-white/90 dark:bg-slate-950/70 px-3 py-1.5 text-[11px] text-slate-800 dark:text-slate-100 placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-amber-400/50"
        />
      </div>

      {/* 底部授权确认操作栏 */}
      <div className="flex flex-col sm:flex-row items-stretch sm:items-center justify-between gap-2 pt-1">
        <div className="text-[10px] text-slate-500 dark:text-slate-400 leading-tight">
          ⚡ 授权后将直接向目标业务接口提交高危指令；拒绝后沙箱将安全中止调用并反馈给模型。
        </div>

        <div className="flex items-center gap-2 justify-end shrink-0 flex-wrap">
          <Button
            size="sm"
            variant="ghost"
            disabled={isResolving}
            onClick={() => onDecide('reject', { feedback: feedbackText.trim() || undefined, cancelRun: true })}
            className="h-8 px-2.5 text-[11px] text-slate-500 hover:text-rose-600 dark:text-slate-400 dark:hover:text-rose-400 cursor-pointer"
          >
            拒绝并终止任务
          </Button>

          <Button
            size="sm"
            variant="outline"
            disabled={isResolving}
            onClick={() => onDecide('reject', { feedback: feedbackText.trim() || undefined, cancelRun: false })}
            className="h-8 px-3.5 text-xs text-rose-600 dark:text-rose-400 border-rose-200 dark:border-rose-900 hover:bg-rose-50 dark:hover:bg-rose-950/50 hover:border-rose-300 font-semibold cursor-pointer"
          >
            {isResolving ? <Loader2 className="h-3.5 w-3.5 animate-spin mr-1" /> : <XCircle className="h-3.5 w-3.5 mr-1" />}
            <span>拒绝此操作 (Reject)</span>
          </Button>

          {(approval.kind === 'permission_rule' || approval.allow_always) && (
            <Button
              size="sm"
              variant="outline"
              disabled={isResolving}
              onClick={() => handleApproveWithOptionalArgs('always')}
              className="h-8 px-3.5 text-xs text-emerald-700 dark:text-emerald-300 border-emerald-300 dark:border-emerald-800 hover:bg-emerald-50 dark:hover:bg-emerald-950/40 font-semibold cursor-pointer"
            >
              {isResolving ? <Loader2 className="h-3.5 w-3.5 animate-spin mr-1" /> : <CheckCircle2 className="h-3.5 w-3.5 mr-1" />}
              <span>始终允许</span>
            </Button>
          )}

          <Button
            size="sm"
            disabled={isResolving}
            onClick={() => handleApproveWithOptionalArgs('approve')}
            className="h-8 px-4 text-xs bg-emerald-600 hover:bg-emerald-500 text-white font-bold shadow-md hover:shadow-lg transition-all cursor-pointer"
          >
            {isResolving ? <Loader2 className="h-3.5 w-3.5 animate-spin mr-1" /> : <CheckCircle2 className="h-3.5 w-3.5 mr-1" />}
            <span>{isEditingArgs && approval.editable_args ? '按新参数允许执行' : '允许执行 (Approve)'}</span>
          </Button>
        </div>
      </div>
    </div>
  )
}
