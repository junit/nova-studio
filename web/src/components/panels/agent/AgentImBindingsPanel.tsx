import React, { useCallback, useEffect, useState } from 'react'
import {
  Copy,
  History,
  Key,
  Loader2,
  MessageSquare,
  Plus,
  RefreshCw,
  Shield,
  Trash2,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { copyText } from '@/lib/clipboard'
import { extractApiError } from '@/lib/http'
import {
  DEFAULT_PROGRESS_NOTIFY_SECONDS,
  formatImEventStatus,
  formatProgressNotifyBadge,
  normalizeProgressNotifySeconds,
  type ImEventStatusTone,
} from '@/lib/im-bindings'

export interface ImBindingItem {
  binding_id: string
  bot_id: string
  channel: 'wecom' | 'feishu' | 'dingtalk'
  name: string
  enabled: boolean
  webhook_path: string
  reply_webhook_masked: string
  has_reply_webhook: boolean
  openapi_summary?: string
  has_openapi_reply?: boolean
  reply_mode?: 'openapi' | 'webhook' | 'none'
  allowed_senders: string[]
  allow_approvals: boolean
  read_only_mode: boolean
  progress_notify_seconds?: number
  created_at: number
  updated_at: number
}

interface ImEventItem {
  event_key: string
  external_event_id: string
  sender_id: string
  kind: string
  status: string
  inbound_preview: string
  reply_preview: string
  error_message: string
  created_at: number
}

interface Props {
  botId: string
  showToast: (toast: { type: 'success' | 'error' | 'info'; message: string }) => void
}

const CHANNEL_LABELS: Record<string, string> = {
  wecom: '企业微信',
  feishu: '飞书',
  dingtalk: '钉钉',
}

function formatEpoch(ts: number | null | undefined): string {
  if (!ts) return '—'
  try {
    return new Date(ts * 1000).toLocaleString('zh-CN', { hour12: false })
  } catch {
    return '—'
  }
}

function eventStatusBadgeClass(tone: ImEventStatusTone): string {
  switch (tone) {
    case 'emerald':
      return 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300'
    case 'amber':
      return 'bg-amber-100 text-amber-700 dark:bg-amber-950/60 dark:text-amber-300'
    case 'blue':
      return 'bg-blue-100 text-blue-700 dark:bg-blue-950/60 dark:text-blue-300'
    case 'rose':
      return 'bg-rose-100 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300'
    default:
      return 'bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300'
  }
}

export const AgentImBindingsPanel: React.FC<Props> = ({ botId, showToast }) => {
  const [bindings, setBindings] = useState<ImBindingItem[]>([])
  const [loading, setLoading] = useState(false)
  const [showCreate, setShowCreate] = useState(false)
  const [saving, setSaving] = useState(false)
  const [busyId, setBusyId] = useState<string | null>(null)
  const [oneTimeSecret, setOneTimeSecret] = useState<{ label: string; value: string } | null>(null)
  const [expandedEventsId, setExpandedEventsId] = useState<string | null>(null)
  const [eventsMap, setEventsMap] = useState<Record<string, ImEventItem[]>>({})
  const [loadingEventsId, setLoadingEventsId] = useState<string | null>(null)

  const [channel, setChannel] = useState<'wecom' | 'feishu' | 'dingtalk'>('wecom')
  const [name, setName] = useState('')
  const [signingSecret, setSigningSecret] = useState('')
  const [encodingAesKey, setEncodingAesKey] = useState('')
  const [receiveId, setReceiveId] = useState('')
  const [appId, setAppId] = useState('')
  const [appSecret, setAppSecret] = useState('')
  const [agentId, setAgentId] = useState('')
  const [apiBaseUrl, setApiBaseUrl] = useState('')
  const [replyWebhookUrl, setReplyWebhookUrl] = useState('')
  const [allowedSenders, setAllowedSenders] = useState('')
  const [allowApprovals, setAllowApprovals] = useState(true)
  const [readOnlyMode, setReadOnlyMode] = useState(false)
  const [progressNotifySeconds, setProgressNotifySeconds] = useState<string>(
    String(DEFAULT_PROGRESS_NOTIFY_SECONDS),
  )

  const loadBindings = useCallback(async () => {
    if (!botId) return
    setLoading(true)
    try {
      const res = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/im-bindings`, {
        credentials: 'same-origin',
      })
      if (!res.ok) throw new Error(await extractApiError(res, '加载 IM 通道失败'))
      const data = await res.json()
      setBindings(Array.isArray(data.bindings) ? (data.bindings as ImBindingItem[]) : [])
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '加载 IM 通道失败' })
    } finally {
      setLoading(false)
    }
  }, [botId, showToast])

  useEffect(() => {
    void loadBindings()
  }, [loadBindings])

  const resetForm = () => {
    setChannel('wecom')
    setName('')
    setSigningSecret('')
    setEncodingAesKey('')
    setReceiveId('')
    setAppId('')
    setAppSecret('')
    setAgentId('')
    setApiBaseUrl('')
    setReplyWebhookUrl('')
    setAllowedSenders('')
    setAllowApprovals(true)
    setReadOnlyMode(false)
    setProgressNotifySeconds(String(DEFAULT_PROGRESS_NOTIFY_SECONDS))
  }

  const handleCreate = async () => {
    if (saving) return
    setSaving(true)
    try {
      const senders = allowedSenders
        .split(/[,，\n]+/)
        .map((s) => s.trim())
        .filter(Boolean)
      const res = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/im-bindings`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          channel,
          name: name.trim(),
          signing_secret: signingSecret.trim(),
          encoding_aes_key: encodingAesKey.trim(),
          encrypt_key: channel === 'feishu' ? encodingAesKey.trim() : '',
          receive_id: receiveId.trim(),
          app_id: appId.trim(),
          app_secret: appSecret.trim(),
          agent_id: channel === 'wecom' ? agentId.trim() : '',
          api_base_url: apiBaseUrl.trim(),
          reply_webhook_url: replyWebhookUrl.trim(),
          allowed_senders: senders,
          allow_approvals: allowApprovals,
          read_only_mode: readOnlyMode,
          progress_notify_seconds: normalizeProgressNotifySeconds(progressNotifySeconds),
        }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok || !data.success) {
        throw new Error(data.detail || data.error || '创建 IM 绑定失败')
      }
      if (data.signing_secret) {
        setOneTimeSecret({
          label: `${CHANNEL_LABELS[channel] || channel} 签名密钥 / Token（仅展示一次，请妥善保存）`,
          value: String(data.signing_secret),
        })
      }
      resetForm()
      setShowCreate(false)
      await loadBindings()
      showToast({ type: 'success', message: '已创建 IM 双向通道绑定' })
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '创建失败' })
    } finally {
      setSaving(false)
    }
  }

  const handleToggleEnabled = async (item: ImBindingItem) => {
    if (busyId) return
    setBusyId(item.binding_id)
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/im-bindings/${encodeURIComponent(item.binding_id)}`,
        {
          method: 'PATCH',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: !item.enabled }),
        },
      )
      if (!res.ok) throw new Error(await extractApiError(res, '更新状态失败'))
      await loadBindings()
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '更新状态失败' })
    } finally {
      setBusyId(null)
    }
  }

  const handleDelete = async (item: ImBindingItem) => {
    if (busyId) return
    setBusyId(item.binding_id)
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/im-bindings/${encodeURIComponent(item.binding_id)}`,
        { method: 'DELETE', credentials: 'same-origin' },
      )
      if (!res.ok) throw new Error(await extractApiError(res, '删除绑定失败'))
      setBindings((prev) => prev.filter((b) => b.binding_id !== item.binding_id))
      showToast({ type: 'success', message: `已删除「${item.name || item.channel}」` })
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '删除失败' })
    } finally {
      setBusyId(null)
    }
  }

  const handleToggleEvents = async (bindingId: string) => {
    if (expandedEventsId === bindingId) {
      setExpandedEventsId(null)
      return
    }
    setExpandedEventsId(bindingId)
    setLoadingEventsId(bindingId)
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/im-bindings/${encodeURIComponent(bindingId)}/events?limit=20`,
        { credentials: 'same-origin' },
      )
      if (!res.ok) throw new Error(await extractApiError(res, '加载事件记录失败'))
      const data = await res.json()
      setEventsMap((prev) => ({
        ...prev,
        [bindingId]: Array.isArray(data.events) ? (data.events as ImEventItem[]) : [],
      }))
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '加载事件失败' })
    } finally {
      setLoadingEventsId(null)
    }
  }

  const handleCopy = async (text: string, label: string) => {
    const ok = await copyText(text)
    showToast({ type: ok ? 'success' : 'error', message: ok ? `已复制${label}` : '复制失败' })
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs text-slate-500 dark:text-slate-400">
          支持企业微信（含 WXBizMsgCrypt XML/AES 加密）、飞书（含 AES-256-CBC 加密）与钉钉双向消息对话与审批回调。
        </p>
        <div className="flex items-center gap-1.5">
          <Button
            type="button"
            size="sm"
            variant="ghost"
            onClick={() => void loadBindings()}
            disabled={loading}
            className="h-8 w-8 p-0 cursor-pointer"
            title="刷新"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          </Button>
          <Button
            type="button"
            size="sm"
            variant={showCreate ? 'outline' : 'default'}
            onClick={() => setShowCreate((v) => !v)}
            className="h-8 text-xs cursor-pointer"
          >
            <Plus className="mr-1 h-3.5 w-3.5" />
            {showCreate ? '收起表单' : '新增 IM 绑定'}
          </Button>
        </div>
      </div>

      {oneTimeSecret && (
        <div className="rounded-xl border border-amber-300 bg-amber-50 p-3 text-xs space-y-1.5 dark:border-amber-700 dark:bg-amber-950/40">
          <div className="flex items-center justify-between gap-2">
            <span className="font-semibold text-amber-900 dark:text-amber-200 flex items-center gap-1.5">
              <Key className="h-3.5 w-3.5" />
              {oneTimeSecret.label}
            </span>
            <button
              type="button"
              onClick={() => setOneTimeSecret(null)}
              className="text-amber-700 hover:underline dark:text-amber-300 cursor-pointer"
            >
              我已保存
            </button>
          </div>
          <div className="flex items-center gap-2">
            <code className="flex-1 truncate rounded bg-white px-2 py-1 font-mono text-[11px] text-slate-800 dark:bg-slate-900 dark:text-slate-100">
              {oneTimeSecret.value}
            </code>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => void handleCopy(oneTimeSecret.value, '签名密钥')}
              className="h-7 px-2 text-[11px] cursor-pointer"
            >
              <Copy className="mr-1 h-3 w-3" />
              复制
            </Button>
          </div>
        </div>
      )}

      {showCreate && (
        <div className="rounded-xl border border-slate-200 bg-slate-50/70 p-4 space-y-3 dark:border-slate-800 dark:bg-slate-950/40">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
            <label className="space-y-1">
              <span className="text-slate-600 dark:text-slate-300 font-medium">渠道类型</span>
              <select
                value={channel}
                onChange={(e) => setChannel(e.target.value as 'wecom' | 'feishu' | 'dingtalk')}
                className="h-9 w-full rounded-lg border border-slate-200 bg-white px-2.5 text-xs dark:border-slate-700 dark:bg-slate-900"
              >
                <option value="wecom">企业微信 (WeCom)</option>
                <option value="feishu">飞书 (Feishu / Lark)</option>
                <option value="dingtalk">钉钉 (DingTalk)</option>
              </select>
            </label>
            <label className="space-y-1">
              <span className="text-slate-600 dark:text-slate-300 font-medium">绑定名称</span>
              <input
                type="text"
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="例如：运维值班群"
                className="h-9 w-full rounded-lg border border-slate-200 bg-white px-2.5 text-xs dark:border-slate-700 dark:bg-slate-900"
              />
            </label>
            <label className="space-y-1">
              <span className="text-slate-600 dark:text-slate-300 font-medium">签名密钥 / Token（留空自动生成）</span>
              <input
                type="password"
                value={signingSecret}
                onChange={(e) => setSigningSecret(e.target.value)}
                placeholder="用于校验回调签名"
                className="h-9 w-full rounded-lg border border-slate-200 bg-white px-2.5 text-xs dark:border-slate-700 dark:bg-slate-900"
              />
            </label>
            <label className="space-y-1">
              <span className="text-slate-600 dark:text-slate-300 font-medium">
                {channel === 'wecom' ? 'EncodingAESKey（可选，开启加密）' : channel === 'feishu' ? 'Encrypt Key（可选，开启加密）' : '加密密钥（可选）'}
              </span>
              <input
                type="password"
                value={encodingAesKey}
                onChange={(e) => setEncodingAesKey(e.target.value)}
                placeholder={channel === 'wecom' ? '43 位 Base64 EncodingAESKey' : '飞书事件加密 Key'}
                className="h-9 w-full rounded-lg border border-slate-200 bg-white px-2.5 text-xs dark:border-slate-700 dark:bg-slate-900"
              />
            </label>
            {channel === 'wecom' && (
              <label className="space-y-1">
                <span className="text-slate-600 dark:text-slate-300 font-medium">企业微信 CorpID / ReceiveId（可选）</span>
                <input
                  type="text"
                  value={receiveId}
                  onChange={(e) => setReceiveId(e.target.value)}
                  placeholder="用于解密时校验来源"
                  className="h-9 w-full rounded-lg border border-slate-200 bg-white px-2.5 text-xs dark:border-slate-700 dark:bg-slate-900"
                />
              </label>
            )}
            <div className="sm:col-span-2 rounded-lg border border-emerald-200/80 bg-emerald-50/40 p-3 space-y-2.5 dark:border-emerald-900/60 dark:bg-emerald-950/20">
              <div className="text-[11px] font-semibold text-emerald-800 dark:text-emerald-300">
                {channel === 'dingtalk'
                  ? '钉钉应用 OpenAPI 凭据（可选，用于安全拉取入站图片与文件附件）'
                  : '应用 OpenAPI 精准回复与附件入库（推荐，支持私聊、精准回帖与附件自动下载）'}
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                <label className="space-y-1">
                  <span className="text-slate-600 dark:text-slate-300 font-medium">
                    {channel === 'wecom'
                      ? 'CorpID（留空复用上方 ReceiveId）'
                      : channel === 'dingtalk'
                        ? 'AppKey (ClientID)'
                        : 'App ID (cli_xxx)'}
                  </span>
                  <input
                    type="text"
                    value={appId}
                    onChange={(e) => setAppId(e.target.value)}
                    placeholder={
                      channel === 'wecom' ? 'ww...' : channel === 'dingtalk' ? 'ding...' : 'cli_...'
                    }
                    className="h-9 w-full rounded-lg border border-slate-200 bg-white px-2.5 text-xs dark:border-slate-700 dark:bg-slate-900"
                  />
                </label>
                <label className="space-y-1">
                  <span className="text-slate-600 dark:text-slate-300 font-medium">
                    {channel === 'wecom'
                      ? '应用 Secret (corpsecret)'
                      : channel === 'dingtalk'
                        ? 'AppSecret (ClientSecret)'
                        : 'App Secret'}
                  </span>
                  <input
                    type="password"
                    value={appSecret}
                    onChange={(e) => setAppSecret(e.target.value)}
                    placeholder="密文存储于密钥库"
                    className="h-9 w-full rounded-lg border border-slate-200 bg-white px-2.5 text-xs dark:border-slate-700 dark:bg-slate-900"
                  />
                </label>
                {channel === 'wecom' && (
                  <label className="space-y-1">
                    <span className="text-slate-600 dark:text-slate-300 font-medium">应用 AgentId</span>
                    <input
                      type="text"
                      value={agentId}
                      onChange={(e) => setAgentId(e.target.value)}
                      placeholder="如 1000002"
                      className="h-9 w-full rounded-lg border border-slate-200 bg-white px-2.5 text-xs dark:border-slate-700 dark:bg-slate-900"
                    />
                  </label>
                )}
                <label className="space-y-1">
                  <span className="text-slate-600 dark:text-slate-300 font-medium">
                    {channel === 'wecom'
                      ? '私有部署 API 地址（可选，默认企微官方）'
                      : channel === 'dingtalk'
                        ? '钉钉 API 地址（可选，默认官方）'
                        : '国际版/私有 API 地址（可选，默认飞书官方）'}
                  </span>
                  <input
                    type="text"
                    value={apiBaseUrl}
                    onChange={(e) => setApiBaseUrl(e.target.value)}
                    placeholder={
                      channel === 'wecom'
                        ? 'https://qyapi.weixin.qq.com'
                        : channel === 'dingtalk'
                          ? 'https://api.dingtalk.com'
                          : 'https://open.feishu.cn'
                    }
                    className="h-9 w-full rounded-lg border border-slate-200 bg-white px-2.5 text-xs dark:border-slate-700 dark:bg-slate-900"
                  />
                </label>
              </div>
            </div>
            <label className="space-y-1 sm:col-span-2">
              <span className="text-slate-600 dark:text-slate-300 font-medium">出站群机器人 Webhook URL（可选 / OpenAPI 失败降级通道）</span>
              <input
                type="text"
                value={replyWebhookUrl}
                onChange={(e) => setReplyWebhookUrl(e.target.value)}
                placeholder="https://..."
                className="h-9 w-full rounded-lg border border-slate-200 bg-white px-2.5 text-xs dark:border-slate-700 dark:bg-slate-900"
              />
            </label>
            <label className="space-y-1 sm:col-span-2">
              <span className="text-slate-600 dark:text-slate-300 font-medium">允许发送者白名单（逗号分隔，留空允许全部）</span>
              <input
                type="text"
                value={allowedSenders}
                onChange={(e) => setAllowedSenders(e.target.value)}
                placeholder="zhangsan, ou_xxx"
                className="h-9 w-full rounded-lg border border-slate-200 bg-white px-2.5 text-xs dark:border-slate-700 dark:bg-slate-900"
              />
            </label>
            <label className="space-y-1 sm:col-span-2">
              <span className="text-slate-600 dark:text-slate-300 font-medium">
                长任务进度播报间隔（秒，0 关闭，最大 600）
              </span>
              <input
                type="number"
                min={0}
                max={600}
                value={progressNotifySeconds}
                onChange={(e) => setProgressNotifySeconds(e.target.value)}
                aria-label="长任务进度播报间隔（秒）"
                className="h-9 w-full sm:w-48 rounded-lg border border-slate-200 bg-white px-2.5 text-xs font-mono dark:border-slate-700 dark:bg-slate-900"
              />
            </label>
          </div>
          <div className="flex flex-wrap items-center gap-4 text-xs text-slate-600 dark:text-slate-300">
            <label className="inline-flex items-center gap-1.5 cursor-pointer">
              <input
                type="checkbox"
                checked={allowApprovals}
                onChange={(e) => setAllowApprovals(e.target.checked)}
              />
              <span>允许 IM 审批回调（/approve、/reject、卡片按钮）</span>
            </label>
            <label className="inline-flex items-center gap-1.5 cursor-pointer">
              <input
                type="checkbox"
                checked={readOnlyMode}
                onChange={(e) => setReadOnlyMode(e.target.checked)}
              />
              <span>只读安全模式</span>
            </label>
          </div>
          <div className="flex justify-end gap-2">
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => {
                resetForm()
                setShowCreate(false)
              }}
              className="h-8 text-xs cursor-pointer"
            >
              取消
            </Button>
            <Button
              type="button"
              size="sm"
              disabled={saving}
              onClick={() => void handleCreate()}
              className="h-8 text-xs cursor-pointer"
            >
              {saving && <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />}
              创建绑定
            </Button>
          </div>
        </div>
      )}

      {loading && bindings.length === 0 ? (
        <div className="flex items-center justify-center py-8 text-xs text-slate-500">
          <Loader2 className="mr-2 h-4 w-4 animate-spin" />
          正在加载 IM 绑定...
        </div>
      ) : bindings.length === 0 ? (
        <div className="rounded-xl border border-dashed border-slate-200 py-10 text-center text-xs text-slate-400 dark:border-slate-800 dark:text-slate-500">
          <MessageSquare className="mx-auto mb-2 h-6 w-6 opacity-50" />
          尚未配置双向 IM 通道；点击右上角「新增 IM 绑定」即可接入企微、飞书或钉钉。
        </div>
      ) : (
        <div className="space-y-2.5">
          {bindings.map((item) => {
            const fullWebhookUrl = `${window.location.origin}${item.webhook_path}`
            const isEventsOpen = expandedEventsId === item.binding_id
            const events = eventsMap[item.binding_id] || []
            return (
              <div
                key={item.binding_id}
                className="rounded-xl border border-slate-200 bg-white p-3.5 space-y-2 dark:border-slate-800 dark:bg-slate-900/60"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2 min-w-0">
                    <span className="rounded-md bg-blue-50 px-1.5 py-0.5 text-[10px] font-semibold text-blue-700 dark:bg-blue-950/60 dark:text-blue-300">
                      {CHANNEL_LABELS[item.channel] || item.channel}
                    </span>
                    <span className="truncate text-xs font-semibold text-slate-900 dark:text-slate-100">
                      {item.name || item.binding_id}
                    </span>
                    <span
                      className={`rounded-md px-1.5 py-0.5 text-[10px] font-medium ${
                        item.enabled
                          ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300'
                          : 'bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-400'
                      }`}
                    >
                      {item.enabled ? '已启用' : '已停用'}
                    </span>
                    {item.read_only_mode && (
                      <span className="inline-flex items-center gap-0.5 rounded-md bg-amber-50 px-1.5 py-0.5 text-[10px] text-amber-700 dark:bg-amber-950/50 dark:text-amber-300">
                        <Shield className="h-2.5 w-2.5" />
                        只读
                      </span>
                    )}
                    {item.allow_approvals && (
                      <span className="rounded-md bg-indigo-50 px-1.5 py-0.5 text-[10px] text-indigo-700 dark:bg-indigo-950/50 dark:text-indigo-300">
                        审批回调
                      </span>
                    )}
                    <span className="rounded-md bg-teal-50 px-1.5 py-0.5 text-[10px] text-teal-700 dark:bg-teal-950/50 dark:text-teal-300">
                      附件入库
                    </span>
                    <span className="rounded-md bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                      {formatProgressNotifyBadge(item.progress_notify_seconds)}
                    </span>
                    {item.has_openapi_reply ? (
                      <span className="rounded-md bg-emerald-50 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300">
                        精准回复 · {item.openapi_summary}
                      </span>
                    ) : item.has_reply_webhook ? (
                      <span className="rounded-md bg-sky-50 px-1.5 py-0.5 text-[10px] font-medium text-sky-700 dark:bg-sky-950/50 dark:text-sky-300">
                        群机器人回复
                      </span>
                    ) : (
                      <span className="rounded-md bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500 dark:bg-slate-800 dark:text-slate-400">
                        仅入站
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-1.5">
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={busyId === item.binding_id}
                      onClick={() => void handleToggleEnabled(item)}
                      className="h-7 px-2 text-[11px] cursor-pointer"
                    >
                      {item.enabled ? '停用' : '启用'}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      onClick={() => void handleToggleEvents(item.binding_id)}
                      className="h-7 px-2 text-[11px] cursor-pointer"
                    >
                      <History className="mr-1 h-3 w-3" />
                      {isEventsOpen ? '收起事件' : '入站日志'}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      disabled={busyId === item.binding_id}
                      onClick={() => void handleDelete(item)}
                      className="h-7 w-7 p-0 text-rose-500 hover:bg-rose-50 dark:hover:bg-rose-950/40 cursor-pointer"
                      title="删除绑定"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-2 text-[11px] text-slate-500 dark:text-slate-400">
                  <code className="rounded bg-slate-100 px-2 py-0.5 font-mono text-[10px] dark:bg-slate-800">
                    {item.webhook_path}
                  </code>
                  <button
                    type="button"
                    onClick={() => void handleCopy(fullWebhookUrl, '回调地址')}
                    className="inline-flex items-center gap-1 text-blue-600 hover:underline dark:text-blue-400 cursor-pointer"
                  >
                    <Copy className="h-3 w-3" />
                    复制完整地址
                  </button>
                  {item.has_reply_webhook && (
                    <span className="truncate font-mono text-[10px]">回复: {item.reply_webhook_masked}</span>
                  )}
                </div>

                {isEventsOpen && (
                  <div className="rounded-lg border border-slate-100 bg-slate-50 p-2.5 space-y-1.5 dark:border-slate-800 dark:bg-slate-950">
                    {loadingEventsId === item.binding_id ? (
                      <div className="flex items-center gap-2 py-2 text-[11px] text-slate-500">
                        <Loader2 className="h-3 w-3 animate-spin" />
                        加载中...
                      </div>
                    ) : events.length === 0 ? (
                      <p className="py-2 text-[11px] text-slate-400">暂无入站事件记录。</p>
                    ) : (
                      events.map((ev) => {
                        const statusMeta = formatImEventStatus(ev.status)
                        return (
                          <div
                            key={ev.event_key}
                            className="rounded border border-slate-200 bg-white px-2.5 py-1.5 text-[10px] space-y-0.5 dark:border-slate-800 dark:bg-slate-900"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2 text-slate-500">
                              <span className="flex flex-wrap items-center gap-1.5">
                                <span>{ev.kind}</span>
                                <span
                                  className={`rounded px-1.5 py-0.5 text-[9px] font-medium ${eventStatusBadgeClass(statusMeta.tone)}`}
                                >
                                  {statusMeta.label}
                                </span>
                                <span>{ev.sender_id || 'unknown'}</span>
                              </span>
                              <span className="font-mono">{formatEpoch(ev.created_at)}</span>
                            </div>
                            {ev.inbound_preview && (
                              <p className="text-slate-700 dark:text-slate-300 truncate">入: {ev.inbound_preview}</p>
                            )}
                            {ev.reply_preview && (
                              <p className="text-slate-500 dark:text-slate-400 truncate">出: {ev.reply_preview}</p>
                            )}
                            {ev.error_message && (
                              <p className="text-rose-600 dark:text-rose-400 truncate">错: {ev.error_message}</p>
                            )}
                          </div>
                        )
                      })
                    )}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
