import React, { useCallback, useEffect, useState } from 'react'
import {
  Bell,
  Clock,
  Copy,
  History,
  Key,
  Loader2,
  MessageSquare,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Trash2,
  Webhook,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { AgentImBindingsPanel } from './AgentImBindingsPanel'
import { copyText } from '@/lib/clipboard'
import { extractApiError } from '@/lib/http'

export interface AutomationItem {
  automation_id: string
  bot_id: string
  name: string
  kind: 'cron' | 'webhook'
  enabled: boolean
  prompt: string
  schedule_expr: string
  timezone: string
  has_webhook_secret: boolean
  webhook_path: string
  notify_channel: 'none' | 'wecom' | 'feishu' | 'dingtalk'
  notify_target_masked: string
  active_run_id: string
  last_run_id: string
  last_run_status: string
  last_run_at: number | null
  next_run_at: number | null
}

interface AutomationRunReceipt {
  exec_id: string
  automation_id: string
  run_id: string
  trigger_source: string
  status: string
  summary_preview: string
  notify_status: string
  notify_error: string
  started_at: number
  finished_at: number | null
}

interface Props {
  isOpen: boolean
  botId: string
  botName: string
  onClose: () => void
  showToast: (toast: { type: 'success' | 'error' | 'info'; message: string }) => void
}

const CRON_PRESETS: ReadonlyArray<{ label: string; expr: string }> = [
  { label: '每天 9:00', expr: '0 9 * * *' },
  { label: '工作日 9:30', expr: '30 9 * * 1-5' },
  { label: '每小时整点', expr: '0 * * * *' },
  { label: '每 30 分钟', expr: '*/30 * * * *' },
]

const CHANNEL_LABELS: Record<string, string> = {
  none: '不推送',
  wecom: '企业微信机器人',
  feishu: '飞书机器人',
  dingtalk: '钉钉机器人',
}

function formatEpoch(ts: number | null | undefined): string {
  if (!ts) return '—'
  try {
    return new Date(ts * 1000).toLocaleString('zh-CN', { hour12: false })
  } catch {
    return '—'
  }
}

export const AgentAutomationDialog: React.FC<Props> = ({
  isOpen,
  botId,
  botName,
  onClose,
  showToast,
}) => {
  const [activeTab, setActiveTab] = useState<'automations' | 'im'>('automations')
  const [items, setItems] = useState<AutomationItem[]>([])
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState('')
  const [showCreateForm, setShowCreateForm] = useState(false)
  const [editingRule, setEditingRule] = useState<AutomationItem | null>(null)
  const [submitting, setSubmitting] = useState(false)

  // 创建表单字段
  const [name, setName] = useState('')
  const [kind, setKind] = useState<'cron' | 'webhook'>('cron')
  const [scheduleExpr, setScheduleExpr] = useState('0 9 * * *')
  const [timezone, setTimezone] = useState('Asia/Shanghai')
  const [prompt, setPrompt] = useState('')
  const [notifyChannel, setNotifyChannel] = useState<'none' | 'wecom' | 'feishu' | 'dingtalk'>('none')
  const [notifyUrl, setNotifyUrl] = useState('')
  const [notifySecret, setNotifySecret] = useState('')

  // 单次密钥弹窗状态
  const [oneTimeSecret, setOneTimeSecret] = useState<{
    title: string
    webhookUrl: string
    secret: string
  } | null>(null)

  // 运行回执查看
  const [runsTarget, setRunsTarget] = useState<AutomationItem | null>(null)
  const [runs, setRuns] = useState<AutomationRunReceipt[]>([])
  const [loadingRuns, setLoadingRuns] = useState(false)

  // 删除确认
  const [deletingTarget, setDeletingTarget] = useState<AutomationItem | null>(null)
  const [deletingBusy, setDeletingBusy] = useState(false)

  const fetchList = useCallback(async () => {
    if (!botId) return
    setLoading(true)
    setLoadError('')
    try {
      const res = await fetch(`/api/agent/automations?bot_id=${encodeURIComponent(botId)}`)
      if (!res.ok) throw new Error(await extractApiError(res, '加载自动化规则失败'))
      const data = await res.json()
      setItems(Array.isArray(data.automations) ? data.automations : [])
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : '加载自动化规则失败')
    } finally {
      setLoading(false)
    }
  }, [botId])

  useEffect(() => {
    if (isOpen && botId) {
      void fetchList()
    }
  }, [isOpen, botId, fetchList])

  useEffect(() => {
    if (!isOpen) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !deletingTarget) {
        onClose()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [isOpen, deletingTarget, onClose])

  if (!isOpen) return null

  const resetForm = () => {
    setEditingRule(null)
    setName('')
    setKind('cron')
    setScheduleExpr('0 9 * * *')
    setTimezone('Asia/Shanghai')
    setPrompt('')
    setNotifyChannel('none')
    setNotifyUrl('')
    setNotifySecret('')
  }

  const startEdit = (item: AutomationItem) => {
    setEditingRule(item)
    setName(item.name)
    setKind(item.kind)
    setScheduleExpr(item.schedule_expr || '0 9 * * *')
    setTimezone(item.timezone || 'Asia/Shanghai')
    setPrompt(item.prompt)
    setNotifyChannel(item.notify_channel)
    setNotifyUrl('')
    setNotifySecret('')
    setShowCreateForm(true)
  }

  const handleSubmitForm = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!name.trim() || !prompt.trim()) {
      showToast({ type: 'error', message: '请填写名称与任务指令' })
      return
    }
    setSubmitting(true)
    try {
      if (editingRule) {
        const body: Record<string, any> = {
          name: name.trim(),
          prompt: prompt.trim(),
          notify_channel: notifyChannel,
        }
        if (editingRule.kind === 'cron') {
          body.schedule_expr = scheduleExpr.trim()
          body.timezone = timezone.trim() || 'Asia/Shanghai'
        }
        if (notifyChannel === 'none') {
          body.notify_url = ''
          body.notify_secret = ''
        } else {
          if (notifyUrl.trim()) body.notify_url = notifyUrl.trim()
          if (notifySecret.trim()) body.notify_secret = notifySecret.trim()
        }
        const res = await fetch(`/api/agent/automations/${encodeURIComponent(editingRule.automation_id)}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        })
        if (!res.ok) throw new Error(await extractApiError(res, '更新自动化规则失败'))
        showToast({ type: 'success', message: '自动化规则已更新' })
        resetForm()
        setShowCreateForm(false)
        await fetchList()
        return
      }
      const res = await fetch('/api/agent/automations', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          bot_id: botId,
          name: name.trim(),
          kind,
          prompt: prompt.trim(),
          enabled: true,
          schedule_expr: kind === 'cron' ? scheduleExpr.trim() : '',
          timezone: timezone.trim() || 'Asia/Shanghai',
          notify_channel: notifyChannel,
          notify_url: notifyChannel === 'none' ? '' : notifyUrl.trim(),
          notify_secret: notifyChannel === 'none' ? '' : notifySecret.trim(),
        }),
      })
      if (!res.ok) throw new Error(await extractApiError(res, '创建自动化规则失败'))
      const data = await res.json()
      showToast({ type: 'success', message: '自动化规则已创建' })
      if (data.webhook_secret && data.automation?.webhook_path) {
        setOneTimeSecret({
          title: `Webhook「${data.automation.name}」触发凭据（仅显示一次）`,
          webhookUrl: `${window.location.origin}${data.automation.webhook_path}`,
          secret: data.webhook_secret,
        })
      }
      resetForm()
      setShowCreateForm(false)
      await fetchList()
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : editingRule ? '更新失败' : '创建失败' })
    } finally {
      setSubmitting(false)
    }
  }

  const handleToggleEnabled = async (item: AutomationItem) => {
    try {
      const res = await fetch(`/api/agent/automations/${encodeURIComponent(item.automation_id)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: !item.enabled }),
      })
      if (!res.ok) throw new Error(await extractApiError(res, '更新状态失败'))
      await fetchList()
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '操作失败' })
    }
  }

  const handleRunNow = async (item: AutomationItem) => {
    try {
      const res = await fetch(`/api/agent/automations/${encodeURIComponent(item.automation_id)}/run`, {
        method: 'POST',
      })
      if (!res.ok) throw new Error(await extractApiError(res, '触发失败'))
      const data = await res.json()
      if (data.status === 'skipped_busy') {
        showToast({ type: 'info', message: '上一次执行仍在进行中，本次已跳过防重入' })
      } else {
        showToast({ type: 'success', message: '已派发后台执行，稍后可在执行记录查看结果' })
      }
      await fetchList()
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '触发失败' })
    }
  }

  const handleRotateSecret = async (item: AutomationItem) => {
    try {
      const res = await fetch(
        `/api/agent/automations/${encodeURIComponent(item.automation_id)}/rotate-secret`,
        { method: 'POST' },
      )
      if (!res.ok) throw new Error(await extractApiError(res, '轮换密钥失败'))
      const data = await res.json()
      setOneTimeSecret({
        title: `已为「${item.name}」生成新 Webhook 密钥（仅显示一次）`,
        webhookUrl: `${window.location.origin}${item.webhook_path}`,
        secret: data.webhook_secret,
      })
      await fetchList()
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '轮换失败' })
    }
  }

  const handleTestNotify = async (item: AutomationItem) => {
    try {
      const res = await fetch(
        `/api/agent/automations/${encodeURIComponent(item.automation_id)}/test-notify`,
        { method: 'POST' },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok || !data.success) {
        throw new Error(data.error || data.detail || '推送测试失败')
      }
      showToast({ type: 'success', message: '测试通知已发送至目标 IM 群' })
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '推送测试失败' })
    }
  }

  const handleOpenRuns = async (item: AutomationItem) => {
    setRunsTarget(item)
    setLoadingRuns(true)
    try {
      const res = await fetch(`/api/agent/automations/${encodeURIComponent(item.automation_id)}/runs`)
      if (!res.ok) throw new Error(await extractApiError(res, '加载执行记录失败'))
      const data = await res.json()
      setRuns(Array.isArray(data.runs) ? data.runs : [])
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '加载回执失败' })
      setRuns([])
    } finally {
      setLoadingRuns(false)
    }
  }

  const handleDeleteConfirm = async () => {
    if (!deletingTarget) return
    setDeletingBusy(true)
    try {
      const res = await fetch(
        `/api/agent/automations/${encodeURIComponent(deletingTarget.automation_id)}`,
        { method: 'DELETE' },
      )
      if (!res.ok) throw new Error(await extractApiError(res, '删除失败'))
      showToast({ type: 'success', message: `已删除规则「${deletingTarget.name}」` })
      if (runsTarget?.automation_id === deletingTarget.automation_id) setRunsTarget(null)
      setDeletingTarget(null)
      await fetchList()
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '删除失败' })
    } finally {
      setDeletingBusy(false)
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/60 backdrop-blur-xs p-3 sm:p-4"
      onClick={() => { if (!deletingTarget) onClose() }}
    >
      <div
        className="w-full max-w-3xl bg-white dark:bg-slate-900 rounded-2xl border border-slate-200 dark:border-slate-800 shadow-2xl flex flex-col max-h-[88vh]"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-slate-200 dark:border-slate-800 px-5 py-3.5 shrink-0">
          <div className="min-w-0">
            <h3 className="text-base font-semibold text-slate-900 dark:text-slate-100 flex items-center gap-2">
              <Clock className="h-4 w-4 text-blue-500 shrink-0" />
              <span className="truncate">定时巡检与 Webhook 触发 — {botName}</span>
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              无人值守自动执行巡检或响应告警回调，结果可推送企微 / 飞书 / 钉钉；高危操作仍自动进入人工审批门禁。
            </p>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            {activeTab === 'automations' && (
              <Button
                type="button"
                size="sm"
                variant={showCreateForm ? 'outline' : 'default'}
                onClick={() => {
                  if (showCreateForm) {
                    resetForm()
                    setShowCreateForm(false)
                  } else {
                    resetForm()
                    setShowCreateForm(true)
                  }
                }}
                className="h-8 text-xs cursor-pointer"
              >
                <Plus className="h-3.5 w-3.5 mr-1" />
                {showCreateForm ? '收起表单' : '新建触发器'}
              </Button>
            )}
            <button
              type="button"
              onClick={onClose}
              className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 p-1.5 rounded-lg cursor-pointer"
              aria-label="关闭弹窗"
              title="关闭 (Esc)"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        <div className="flex items-center gap-2 border-b border-slate-100 dark:border-slate-800 px-5 py-2 shrink-0">
          <button
            type="button"
            onClick={() => setActiveTab('automations')}
            className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer ${
              activeTab === 'automations'
                ? 'bg-blue-50 text-blue-700 dark:bg-blue-950/50 dark:text-blue-300'
                : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'
            }`}
          >
            <Clock className="h-3.5 w-3.5" />
            <span>定时与 Webhook ({items.length})</span>
          </button>
          <button
            type="button"
            onClick={() => setActiveTab('im')}
            className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer ${
              activeTab === 'im'
                ? 'bg-blue-50 text-blue-700 dark:bg-blue-950/50 dark:text-blue-300'
                : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'
            }`}
          >
            <MessageSquare className="h-3.5 w-3.5" />
            <span>IM 双向通道</span>
          </button>
        </div>

        <div className="flex-1 overflow-y-auto p-5 space-y-4">
          {activeTab === 'im' ? (
            <AgentImBindingsPanel botId={botId} showToast={showToast} />
          ) : (
            <>
          {oneTimeSecret && (
            <div className="rounded-xl border border-amber-300 dark:border-amber-700 bg-amber-50 dark:bg-amber-950/40 p-3.5 space-y-2 text-xs">
              <div className="flex items-center justify-between">
                <span className="font-semibold text-amber-900 dark:text-amber-200">{oneTimeSecret.title}</span>
                <button
                  type="button"
                  onClick={() => setOneTimeSecret(null)}
                  className="text-amber-700 dark:text-amber-300 hover:underline cursor-pointer"
                >
                  已妥善保存，关闭
                </button>
              </div>
              <div className="flex items-center gap-2 bg-white dark:bg-slate-900 px-2.5 py-1.5 rounded-lg border border-amber-200 dark:border-amber-800">
                <span className="text-slate-500 shrink-0">POST URL:</span>
                <code className="flex-1 font-mono truncate">{oneTimeSecret.webhookUrl}</code>
                <button
                  type="button"
                  onClick={() => {
                    void copyText(oneTimeSecret.webhookUrl)
                    showToast({ type: 'success', message: '已复制 Webhook 地址' })
                  }}
                  className="text-blue-600 hover:text-blue-700 shrink-0 cursor-pointer"
                >
                  <Copy className="h-3.5 w-3.5" />
                </button>
              </div>
              <div className="flex items-center gap-2 bg-white dark:bg-slate-900 px-2.5 py-1.5 rounded-lg border border-amber-200 dark:border-amber-800">
                <span className="text-slate-500 shrink-0">Bearer / X-Webhook-Secret:</span>
                <code className="flex-1 font-mono truncate">{oneTimeSecret.secret}</code>
                <button
                  type="button"
                  onClick={() => {
                    void copyText(oneTimeSecret.secret)
                    showToast({ type: 'success', message: '已复制密钥（关闭后不可再查看）' })
                  }}
                  className="text-blue-600 hover:text-blue-700 shrink-0 cursor-pointer"
                >
                  <Copy className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
          )}

          {showCreateForm && (
            <form
              onSubmit={handleSubmitForm}
              className="rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/50 p-4 space-y-3 text-xs"
            >
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label className="block font-medium mb-1">规则名称</label>
                  <input
                    type="text"
                    value={name}
                    onChange={(e) => setName(e.target.value)}
                    placeholder="如：早 9 点直播断流巡检"
                    maxLength={120}
                    className="w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 text-sm"
                  />
                </div>
                <div>
                  <label className="block font-medium mb-1">触发方式</label>
                  <select
                    value={kind}
                    disabled={Boolean(editingRule)}
                    onChange={(e) => setKind(e.target.value as 'cron' | 'webhook')}
                    className="w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 text-sm disabled:opacity-60"
                  >
                    <option value="cron">定时巡检（Cron 表达式）</option>
                    <option value="webhook">外部 Webhook 告警触发</option>
                  </select>
                </div>
              </div>

              {kind === 'cron' && (
                <div className="space-y-2">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="text-slate-500">常用预设：</span>
                    {CRON_PRESETS.map((preset) => (
                      <button
                        key={preset.expr}
                        type="button"
                        onClick={() => setScheduleExpr(preset.expr)}
                        className={`px-2 py-0.5 rounded-md border cursor-pointer ${
                          scheduleExpr === preset.expr
                            ? 'bg-blue-50 border-blue-300 text-blue-700 dark:bg-blue-950 dark:border-blue-700 dark:text-blue-300'
                            : 'bg-white border-slate-200 text-slate-600 dark:bg-slate-900 dark:border-slate-700 dark:text-slate-300'
                        }`}
                      >
                        {preset.label}
                      </button>
                    ))}
                  </div>
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <div>
                      <label className="block font-medium mb-1">Cron（分 时 日 月 周）</label>
                      <input
                        type="text"
                        value={scheduleExpr}
                        onChange={(e) => setScheduleExpr(e.target.value)}
                        placeholder="0 9 * * *"
                        className="w-full font-mono rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 text-sm"
                      />
                    </div>
                    <div>
                      <label className="block font-medium mb-1">时区</label>
                      <input
                        type="text"
                        value={timezone}
                        onChange={(e) => setTimezone(e.target.value)}
                        placeholder="Asia/Shanghai"
                        className="w-full font-mono rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 text-sm"
                      />
                    </div>
                  </div>
                </div>
              )}

              <div>
                <label className="block font-medium mb-1">自动化执行指令</label>
                <textarea
                  value={prompt}
                  onChange={(e) => setPrompt(e.target.value)}
                  rows={3}
                  placeholder="明确写清要查哪些接口/指标、如何判断是否异常，以及输出格式要求..."
                  className="w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-2 text-sm"
                />
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 pt-1 border-t border-slate-200 dark:border-slate-800">
                <div>
                  <label className="block font-medium mb-1">IM 推送渠道</label>
                  <select
                    value={notifyChannel}
                    onChange={(e) => setNotifyChannel(e.target.value as 'none' | 'wecom' | 'feishu' | 'dingtalk')}
                    className="w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 text-sm"
                  >
                    <option value="none">仅留存平台回执（不外推）</option>
                    <option value="wecom">企业微信群机器人</option>
                    <option value="feishu">飞书群机器人</option>
                    <option value="dingtalk">钉钉群机器人</option>
                  </select>
                </div>
                {notifyChannel !== 'none' && (
                  <>
                    <div>
                      <label className="block font-medium mb-1">Webhook 地址（HTTPS）</label>
                      <input
                        type="url"
                        value={notifyUrl}
                        onChange={(e) => setNotifyUrl(e.target.value)}
                        placeholder={
                          editingRule && editingRule.notify_target_masked && notifyChannel === editingRule.notify_channel
                            ? '留空保持当前地址不变'
                            : 'https://...'
                        }
                        className="w-full font-mono rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 text-sm"
                      />
                    </div>
                    <div>
                      <label className="block font-medium mb-1">加签密钥（可选）</label>
                      <input
                        type="password"
                        value={notifySecret}
                        onChange={(e) => setNotifySecret(e.target.value)}
                        placeholder={
                          editingRule && editingRule.notify_target_masked && notifyChannel === editingRule.notify_channel
                            ? '留空保持当前密钥不变'
                            : '飞书/钉钉加签 Secret'
                        }
                        className="w-full font-mono rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 text-sm"
                      />
                    </div>
                  </>
                )}
              </div>

              <div className="flex justify-end gap-2 pt-1">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => { setShowCreateForm(false); resetForm() }}
                  className="cursor-pointer"
                >
                  取消
                </Button>
                <Button type="submit" size="sm" disabled={submitting} className="cursor-pointer">
                  {submitting && <Loader2 className="h-3.5 w-3.5 mr-1 animate-spin" />}
                  {editingRule ? '保存修改' : '创建规则'}
                </Button>
              </div>
            </form>
          )}

          {loading ? (
            <div className="py-12 flex items-center justify-center gap-2 text-xs text-slate-400">
              <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
              <span>正在加载自动化规则...</span>
            </div>
          ) : loadError ? (
            <div className="py-10 text-center space-y-2 text-xs text-red-600 dark:text-red-400">
              <p>{loadError}</p>
              <Button type="button" size="sm" variant="outline" onClick={() => void fetchList()}>
                <RefreshCw className="h-3.5 w-3.5 mr-1" /> 重试
              </Button>
            </div>
          ) : items.length === 0 ? (
            <div className="py-12 text-center text-xs text-slate-400 space-y-1">
              <p>当前智能体暂未配置定时巡检或 Webhook 触发器。</p>
              <p>点击右上角「新建触发器」，即可让智能体定时巡检并把报告推送至企业 IM。</p>
            </div>
          ) : (
            <div className="space-y-2.5">
              {items.map((item) => (
                <div
                  key={item.automation_id}
                  className="rounded-xl border border-slate-200 dark:border-slate-800 p-3.5 space-y-2 text-xs"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2 min-w-0">
                      {item.kind === 'cron' ? (
                        <Clock className="h-4 w-4 text-blue-500 shrink-0" />
                      ) : (
                        <Webhook className="h-4 w-4 text-violet-500 shrink-0" />
                      )}
                      <span className="font-semibold text-sm text-slate-900 dark:text-slate-100 truncate">
                        {item.name}
                      </span>
                      <span className="px-2 py-0.5 rounded-full text-[11px] bg-slate-100 dark:bg-slate-800 font-mono">
                        {item.kind === 'cron' ? `${item.schedule_expr} (${item.timezone})` : item.webhook_path}
                      </span>
                      <span
                        className={`px-2 py-0.5 rounded-full text-[11px] ${
                          item.enabled
                            ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300'
                            : 'bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-400'
                        }`}
                      >
                        {item.enabled ? '已启用' : '已暂停'}
                      </span>
                    </div>

                    <div className="flex flex-wrap items-center gap-1.5">
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        onClick={() => startEdit(item)}
                        className="h-7 px-2 text-xs cursor-pointer"
                      >
                        <Pencil className="h-3 w-3 mr-1" /> 编辑
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        onClick={() => void handleToggleEnabled(item)}
                        className="h-7 px-2 text-xs cursor-pointer"
                      >
                        {item.enabled ? '暂停' : '启用'}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        onClick={() => void handleRunNow(item)}
                        className="h-7 px-2 text-xs cursor-pointer"
                        title="立即试跑一次"
                      >
                        <Play className="h-3 w-3 mr-1" /> 试跑
                      </Button>
                      {item.kind === 'webhook' && (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onClick={() => void handleRotateSecret(item)}
                          className="h-7 px-2 text-xs cursor-pointer"
                          title="轮换 Webhook 密钥"
                        >
                          <Key className="h-3 w-3 mr-1" /> 换密钥
                        </Button>
                      )}
                      {item.notify_channel !== 'none' && (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onClick={() => void handleTestNotify(item)}
                          className="h-7 px-2 text-xs cursor-pointer"
                          title="发送 IM 测试推送"
                        >
                          <Bell className="h-3 w-3 mr-1" /> 测推送
                        </Button>
                      )}
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        onClick={() => void handleOpenRuns(item)}
                        className="h-7 px-2 text-xs cursor-pointer"
                      >
                        <History className="h-3 w-3 mr-1" /> 回执
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        onClick={() => setDeletingTarget(item)}
                        className="h-7 px-2 text-xs text-red-600 hover:text-red-700 cursor-pointer"
                        aria-label={`删除 ${item.name}`}
                      >
                        <Trash2 className="h-3 w-3" />
                      </Button>
                    </div>
                  </div>

                  <p className="text-slate-600 dark:text-slate-300 line-clamp-2">{item.prompt}</p>

                  <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-slate-500 dark:text-slate-400 tabular-nums">
                    {item.kind === 'cron' && <span>下次触发：{formatEpoch(item.next_run_at)}</span>}
                    <span>上次执行：{formatEpoch(item.last_run_at)}（{item.last_run_status || '未执行'}）</span>
                    <span>
                      推送：{CHANNEL_LABELS[item.notify_channel] || item.notify_channel}
                      {item.notify_target_masked ? ` · ${item.notify_target_masked}` : ''}
                    </span>
                  </div>
                </div>
              ))}
            </div>
          )}

          {runsTarget && (
            <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/50 p-3.5 space-y-2 text-xs">
              <div className="flex items-center justify-between">
                <span className="font-semibold">执行回执 — {runsTarget.name}</span>
                <button
                  type="button"
                  onClick={() => setRunsTarget(null)}
                  className="text-slate-400 hover:text-slate-600 cursor-pointer"
                >
                  收起
                </button>
              </div>
              {loadingRuns ? (
                <div className="py-4 flex items-center justify-center gap-2 text-slate-400">
                  <Loader2 className="h-3.5 w-3.5 animate-spin" /> 加载中...
                </div>
              ) : runs.length === 0 ? (
                <div className="py-4 text-center text-slate-400">暂无执行回执</div>
              ) : (
                <div className="space-y-1.5 max-h-56 overflow-y-auto">
                  {runs.map((r) => (
                    <div
                      key={r.exec_id}
                      className="rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-2.5 space-y-1"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] tabular-nums">
                        <span className="font-mono">
                          [{r.trigger_source}] 状态: <strong>{r.status}</strong> · 通知: {r.notify_status}
                        </span>
                        <span className="text-slate-400">{formatEpoch(r.started_at)}</span>
                      </div>
                      {r.summary_preview && (
                        <p className="text-slate-600 dark:text-slate-300 whitespace-pre-wrap line-clamp-3">
                          {r.summary_preview}
                        </p>
                      )}
                      {r.notify_error && (
                        <p className="text-red-500">通知失败：{r.notify_error}</p>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
            </>
          )}
        </div>
      </div>

      {deletingTarget && (
        <ConfirmationDialog
          title={`删除自动化规则“${deletingTarget.name}”？`}
          description="删除后将停止定时调度并失效对应 Webhook 地址，历史执行回执也会一并清理。"
          confirmLabel="确认删除"
          destructive
          busy={deletingBusy}
          onCancel={() => { if (!deletingBusy) setDeletingTarget(null) }}
          onConfirm={() => void handleDeleteConfirm()}
        />
      )}
    </div>
  )
}
