import { useState, type Dispatch, type MutableRefObject, type SetStateAction } from 'react'
import {
  applyQuestionResolution,
} from '@/lib/agent-questions'
import type {
  AgentQuestionAnswer,
  AgentQuestionData,
} from '@/lib/agent-questions'
import { applySecureFormResolution } from '@/lib/agent-secure-forms'
import type { AgentSecureFormData } from '@/lib/agent-secure-forms'
import type { ApprovalDecisionOptions } from './ConsentGateCard'
import type {
  ActiveRunSummary,
  ChatMessage,
} from './types'

type ActiveRunsMap = Record<string, ActiveRunSummary>

interface UseAgentInteractionsOptions {
  activeBotId: string
  requestEpochRef: MutableRefObject<number>
  isCurrentBotRequest: (botId: string, epoch: number) => boolean
  isStopping: boolean
  historyDeleteControllerRef: MutableRefObject<AbortController | null>
  questionSubmissionRef: MutableRefObject<AbortController | null>
  approvalSubmissionRef: MutableRefObject<AbortController | null>
  activeRunsMap: ActiveRunsMap
  setMessages: Dispatch<SetStateAction<ChatMessage[]>>
  attachResumedRun?: (botId: string, resumedRunId: string) => void
  onDurableDecisionSettled?: (
    botId: string,
    approvalId: string,
    decision?: 'approve' | 'reject' | 'expired',
  ) => void
  onSecureFormSettled?: (botId: string, formId: string) => void
  showToast: (
    toast: { type: 'success' | 'error' | 'info'; message: string },
    duration?: number,
  ) => void
}

export function useAgentInteractions({
  activeBotId,
  requestEpochRef,
  isCurrentBotRequest,
  isStopping,
  historyDeleteControllerRef,
  questionSubmissionRef,
  approvalSubmissionRef,
  activeRunsMap,
  setMessages,
  attachResumedRun,
  onDurableDecisionSettled,
  onSecureFormSettled,
  showToast,
}: UseAgentInteractionsOptions) {
  const [isResolvingApproval, setIsResolvingApproval] = useState<string | null>(null)
  const [submittingQuestionId, setSubmittingQuestionId] = useState<string | null>(null)
  const [submittingSecureFormId, setSubmittingSecureFormId] = useState<string | null>(null)

  const invalidateInteractionRequests = () => {
    questionSubmissionRef.current?.abort()
    questionSubmissionRef.current = null
    approvalSubmissionRef.current?.abort()
    approvalSubmissionRef.current = null
    setSubmittingQuestionId(null)
    setSubmittingSecureFormId(null)
    setIsResolvingApproval(null)
  }

  const handleApprovalDecision = async (
    approvalId: string,
    decision: 'approve' | 'always' | 'reject',
    options?: ApprovalDecisionOptions,
  ) => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!isCurrentBotRequest(botId, requestEpoch) || isStopping
      || historyDeleteControllerRef.current || approvalSubmissionRef.current) return
    const controller = new AbortController()
    approvalSubmissionRef.current = controller
    const isCurrentSubmission = () =>
      isCurrentBotRequest(botId, requestEpoch)
      && approvalSubmissionRef.current === controller
    try {
      setIsResolvingApproval(approvalId)
      const requestBody: Record<string, unknown> = { decision }
      if (options?.modifiedArgs) requestBody.modified_args = options.modifiedArgs
      if (options?.feedback) requestBody.feedback = options.feedback
      if (typeof options?.cancelRun === 'boolean') requestBody.cancel_run = options.cancelRun
      const response = await fetch(
        `/api/agent/bots/${botId}/approvals/${encodeURIComponent(approvalId)}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(requestBody),
          signal: controller.signal,
        },
      )
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}))
        if (response.status === 410 && isCurrentSubmission()) {
          setMessages((previous) =>
            previous.map((message) =>
              message.pendingApproval?.approval_id === approvalId
                ? { ...message, pendingApproval: { ...message.pendingApproval, decision: 'expired' } }
                : message,
            ),
          )
          onDurableDecisionSettled?.(botId, approvalId, 'expired')
        } else if (response.status === 409 && isCurrentSubmission()) {
          onDurableDecisionSettled?.(botId, approvalId, undefined)
        }
        throw new Error(errorData.detail || '提交授权决议失败')
      }
      const resultData = await response.json().catch(() => ({}))
      if (!isCurrentSubmission()) return
      const isAllowed = decision === 'approve' || decision === 'always'
      const resumedRunId =
        typeof resultData?.resumed_run_id === 'string' && resultData.resumed_run_id
          ? resultData.resumed_run_id
          : ''
      const isInlineMode = resultData?.mode === 'inline'
      showToast({
        type: isAllowed ? 'success' : 'info',
        message: resumedRunId && !isAllowed
          ? '已拒绝并反馈给智能体，正在重新调整执行方案'
          : resumedRunId && isAllowed
            ? '已批准，正在自动执行并唤醒智能体继续收尾'
            : isInlineMode && !isAllowed
              ? '已拒绝本次操作，智能体将继续回复'
              : decision === 'always'
                ? '已授权并记住「始终允许」规则'
                : decision === 'approve'
                  ? '已授权高危操作执行'
                  : options?.cancelRun
                    ? '已拒绝此操作并终止任务'
                    : '已拒绝此高危操作',
      })
      setMessages((previous) =>
        previous.map((message) => {
          if (message.pendingApproval?.approval_id !== approvalId) return message
          const isNonBlocking = Boolean(
            isInlineMode ||
            message.pendingApproval.non_blocking ||
            message.pendingApproval.kind === 'page_action',
          )
          return {
            ...message,
            pendingApproval: {
              ...message.pendingApproval,
              decision: decision === 'reject' && options?.cancelRun ? 'cancelled' : decision,
            },
            streamStatus: resumedRunId || isAllowed || isNonBlocking ? 'executing' : 'done',
          }
        })
      )
      onDurableDecisionSettled?.(botId, approvalId, decision === 'always' ? 'approve' : decision)
      if (resumedRunId) {
        attachResumedRun?.(botId, resumedRunId)
      }
    } catch (error: any) {
      if (isCurrentSubmission() && error.name !== 'AbortError') {
        showToast({ type: 'error', message: error.message || '操作失败' })
      }
    } finally {
      if (approvalSubmissionRef.current === controller) {
        approvalSubmissionRef.current = null
        if (isCurrentBotRequest(botId, requestEpoch)) setIsResolvingApproval(null)
      }
    }
  }

  const updateQuestionCard = (
    questionId: string,
    update: (question: AgentQuestionData) => AgentQuestionData,
  ) => {
    setMessages((previous) =>
      previous.map((message) =>
        message.questionCards?.some((question) => question.question_id === questionId)
          ? {
              ...message,
              questionCards: message.questionCards.map((question) =>
                question.question_id === questionId ? update(question) : question
              ),
            }
          : message
      )
    )
  }

  const handleQuestionResponse = async (
    question: AgentQuestionData,
    action: 'answer' | 'skip' | 'reply',
    body: { answers?: AgentQuestionAnswer[]; text?: string } = {},
  ): Promise<boolean> => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!isCurrentBotRequest(botId, requestEpoch) || isStopping
      || historyDeleteControllerRef.current || questionSubmissionRef.current
      || question.status !== 'pending') return false
    const runId = question.run_id || activeRunsMap[botId]?.run_id
    if (!botId || !runId) {
      showToast({ type: 'error', message: '无法定位当前任务，请刷新页面后重试' })
      return false
    }
    const controller = new AbortController()
    questionSubmissionRef.current = controller
    const isCurrentSubmission = () =>
      isCurrentBotRequest(botId, requestEpoch)
      && questionSubmissionRef.current === controller
    try {
      setSubmittingQuestionId(question.question_id)
      const response = await fetch(
        `/api/agent/bots/${botId}/questions/${encodeURIComponent(question.question_id)}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            run_id: runId,
            action,
            answers: body.answers || [],
            text: body.text,
          }),
          signal: controller.signal,
        },
      )
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}))
        if (!isCurrentSubmission()) return false
        if (response.status === 404 || response.status === 409) {
          updateQuestionCard(question.question_id, (current) =>
            current.status === 'pending' ? { ...current, status: 'closed' } : current
          )
        }
        throw new Error(
          typeof errorData.detail === 'string'
            ? errorData.detail
            : '提交回答失败，请检查后重试',
        )
      }
      const resultData = await response.json().catch(() => ({}))
      if (!isCurrentSubmission()) return false
      const status = action === 'answer' ? 'answered' : action === 'skip' ? 'skipped' : 'replied'
      const resumedRunId =
        typeof resultData?.resumed_run_id === 'string' && resultData.resumed_run_id
          ? resultData.resumed_run_id
          : ''
      updateQuestionCard(question.question_id, (current) =>
        applyQuestionResolution(current, {
          question_id: current.question_id,
          status,
          answers: (body.answers || []).map((answer) => ({
            ...answer,
            question: current.questions.find((item) => item.id === answer.question_id)?.question,
          })),
          text: body.text,
        })
      )
      if (resumedRunId) {
        setMessages((previous) =>
          previous.map((message) =>
            message.questionCards?.some((q) => q.question_id === question.question_id)
              ? { ...message, streamStatus: 'executing' }
              : message
          )
        )
        attachResumedRun?.(botId, resumedRunId)
      }
      return true
    } catch (error: any) {
      if (isCurrentSubmission() && error.name !== 'AbortError') {
        showToast({ type: 'error', message: error.message || '提交回答失败' })
      }
      return false
    } finally {
      if (questionSubmissionRef.current === controller) {
        questionSubmissionRef.current = null
        if (isCurrentBotRequest(botId, requestEpoch)) setSubmittingQuestionId(null)
      }
    }
  }

  const updateSecureFormCard = (
    formId: string,
    update: (form: AgentSecureFormData) => AgentSecureFormData,
  ) => {
    setMessages((previous) =>
      previous.map((message) =>
        message.secureFormCards?.some((form) => form.form_id === formId)
          ? {
              ...message,
              secureFormCards: message.secureFormCards.map((form) =>
                form.form_id === formId ? update(form) : form
              ),
            }
          : message
      )
    )
  }

  const handleSecureFormSubmit = async (
    form: AgentSecureFormData,
    action: 'submit' | 'cancel',
    values: Record<string, string> = {},
  ): Promise<boolean> => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!isCurrentBotRequest(botId, requestEpoch) || isStopping
      || historyDeleteControllerRef.current || submittingSecureFormId
      || form.status !== 'pending' || !botId) return false
    try {
      setSubmittingSecureFormId(form.form_id)
      const response = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/secure-forms/${encodeURIComponent(form.form_id)}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            action,
            values: action === 'submit' ? values : {},
          }),
        },
      )
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}))
        if (!isCurrentBotRequest(botId, requestEpoch)) return false
        if (response.status === 404 || response.status === 409) {
          updateSecureFormCard(form.form_id, (current) =>
            current.status === 'pending' ? { ...current, status: 'closed' } : current
          )
          onSecureFormSettled?.(botId, form.form_id)
        }
        throw new Error(
          typeof errorData.detail === 'string'
            ? errorData.detail
            : '提交加密表单失败，请检查后重试',
        )
      }
      const resultData = await response.json().catch(() => ({}))
      if (!isCurrentBotRequest(botId, requestEpoch)) return false
      const savedFields = Array.isArray(resultData?.saved_fields)
        ? resultData.saved_fields.filter((item: unknown): item is string => typeof item === 'string')
        : []
      const resumedRunId =
        typeof resultData?.resumed_run_id === 'string' && resultData.resumed_run_id
          ? resultData.resumed_run_id
          : ''
      updateSecureFormCard(form.form_id, (current) =>
        applySecureFormResolution(current, {
          status: action === 'submit' ? 'submitted' : 'cancelled',
          saved_fields: savedFields,
        })
      )
      onSecureFormSettled?.(botId, form.form_id)
      if (resumedRunId) {
        setMessages((previous) =>
          previous.map((message) =>
            message.secureFormCards?.some((item) => item.form_id === form.form_id)
              ? { ...message, streamStatus: 'executing' }
              : message
          )
        )
        attachResumedRun?.(botId, resumedRunId)
      }
      return true
    } catch (error: any) {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        showToast({ type: 'error', message: error?.message || '提交加密表单失败' })
      }
      return false
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) setSubmittingSecureFormId(null)
    }
  }

  return {
    isResolvingApproval,
    submittingQuestionId,
    submittingSecureFormId,
    invalidateInteractionRequests,
    handleApprovalDecision,
    handleQuestionResponse,
    handleSecureFormSubmit,
  }
}
