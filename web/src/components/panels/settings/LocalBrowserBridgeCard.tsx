import React, { useCallback, useEffect, useRef, useState } from 'react'
import {
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Copy,
  Download,
  FileSearch,
  Globe,
  KeyRound,
  Keyboard,
  Loader2,
  MousePointerClick,
  PenLine,
  RefreshCw,
  Unplug,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { getAccessToken } from '@/lib/auth'
import type { BrowserBackendPreference } from '@/lib/browser-live-layout'
import { copyText } from '@/lib/clipboard'
import { extractApiError } from '@/lib/http'

interface LocalBrowserDevice {
  device_id: string
  label: string
  extension_version: string
  browser_name: string
  connected: boolean
  last_seen_at: number
  created_at: number
}

interface LocalBrowserStatus {
  enabled: boolean
  paired: boolean
  connected: boolean
  device: LocalBrowserDevice | null
  preferred_backend: BrowserBackendPreference
  extension_package_available: boolean
  min_extension_version: string
  recommended_extension_version?: string
  update_available?: boolean
  protocol_version: number
}

interface LocalBrowserBridgeCardProps {
  showToast?: (toast: { type: 'success' | 'error' | 'info' | 'warning'; message: string }) => void
}

function authHeaders(): Record<string, string> | undefined {
  const token = getAccessToken()
  return token ? { Authorization: `Bearer ${token}` } : undefined
}

function formatLastSeen(tsSeconds: number): string {
  if (!Number.isFinite(tsSeconds) || tsSeconds <= 0) return '-'
  try {
    return new Date(tsSeconds * 1000).toLocaleString('zh-CN', {
      dateStyle: 'short',
      timeStyle: 'short',
    })
  } catch {
    return '-'
  }
}

const PREF_OPTIONS: Array<{ value: BrowserBackendPreference; label: string; hint: string }> = [
  { value: 'auto', label: '自动优先本机', hint: '扩展在线时优先用本机 Chrome，离线自动回退云端沙箱' },
  { value: 'local', label: '仅本机扩展', hint: '始终优先使用本机 Chrome 扩展（离线时不回退容器）' },
  { value: 'sandbox', label: '仅云端沙箱', hint: '始终使用隔离 Docker 浏览器容器' },
]

export const LocalBrowserBridgeCard: React.FC<LocalBrowserBridgeCardProps> = ({ showToast }) => {
  const [status, setStatus] = useState<LocalBrowserStatus | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [busy, setBusy] = useState(false)
  const [downloading, setDownloading] = useState(false)
  const [showPairingFlow, setShowPairingFlow] = useState(false)
  const [showInstallGuide, setShowInstallGuide] = useState(false)
  const [confirmRevoke, setConfirmRevoke] = useState(false)
  const [pairingBundle, setPairingBundle] = useState('')
  const [pairExpiresAt, setPairExpiresAt] = useState(0)
  const [copiedBundle, setCopiedBundle] = useState(false)
  const [remainingSeconds, setRemainingSeconds] = useState(0)
  const [error, setError] = useState('')
  const prevStatusRef = useRef<LocalBrowserStatus | null>(null)

  const fetchStatus = useCallback(async (initial = false) => {
    if (initial) setLoading(true)
    else setRefreshing(true)
    try {
      const res = await fetch('/api/agent/me/local-browser', {
        cache: 'no-store',
        headers: authHeaders(),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '无法读取本机浏览器扩展状态'))
      }
      const data = (await res.json()) as LocalBrowserStatus
      const prev = prevStatusRef.current
      const prevDevId = prev?.device?.device_id || ''
      const nextDevId = data.device?.device_id || ''
      if ((nextDevId && nextDevId !== prevDevId) || (data.connected && !prev?.connected)) {
        setPairingBundle('')
        setPairExpiresAt(0)
        setCopiedBundle(false)
        setShowPairingFlow(false)
      }
      prevStatusRef.current = data
      setStatus(data)
      setError('')
    } catch (err) {
      if (initial) {
        setError(err instanceof Error ? err.message : '读取本机浏览器扩展状态失败')
      }
    } finally {
      setLoading(false)
      setRefreshing(false)
    }
  }, [])

  useEffect(() => {
    void fetchStatus(true)
    const timer = window.setInterval(() => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      void fetchStatus(false)
    }, 5000)
    return () => window.clearInterval(timer)
  }, [fetchStatus])

  useEffect(() => {
    if (!pairingBundle || !pairExpiresAt) {
      setRemainingSeconds(0)
      return
    }
    const tick = () => {
      const left = Math.max(0, Math.ceil((pairExpiresAt - Date.now()) / 1000))
      setRemainingSeconds(left)
      if (left <= 0) {
        setPairingBundle('')
        setPairExpiresAt(0)
        setCopiedBundle(false)
      }
    }
    tick()
    const timer = window.setInterval(tick, 1000)
    return () => window.clearInterval(timer)
  }, [pairingBundle, pairExpiresAt])

  const handleDownloadZip = async () => {
    if (downloading) return
    setDownloading(true)
    setError('')
    try {
      const res = await fetch('/api/agent/me/local-browser/extension.zip', {
        cache: 'no-store',
        headers: authHeaders(),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '下载扩展包失败'))
      }
      const blob = await res.blob()
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = 'nova-browser-bridge.zip'
      anchor.click()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
      showToast?.({ type: 'success', message: '已开始下载 nova-browser-bridge.zip' })
    } catch (err) {
      const message = err instanceof Error ? err.message : '下载扩展包失败'
      setError(message)
      showToast?.({ type: 'error', message })
    } finally {
      setDownloading(false)
    }
  }

  const handleGeneratePair = async () => {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      let bundle = pairingBundle
      if (!bundle || pairExpiresAt <= Date.now()) {
        const res = await fetch('/api/agent/me/local-browser/pair', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            ...(authHeaders() || {}),
          },
          body: JSON.stringify({ label: '' }),
        })
        if (!res.ok) {
          throw new Error(await extractApiError(res, '生成配对码失败'))
        }
        const data = await res.json()
        bundle = String(data.pairing_bundle || data.pairing_code || '')
        const expMs =
          typeof data.expires_at === 'number' && Number.isFinite(data.expires_at)
            ? data.expires_at * 1000
            : Date.now() + 5 * 60 * 1000
        setPairingBundle(bundle)
        setPairExpiresAt(expMs)
      }
      const ok = await copyText(bundle)
      setCopiedBundle(ok)
      showToast?.({
        type: ok ? 'success' : 'info',
        message: ok
          ? '配对包已复制到剪贴板，5 分钟内有效'
          : '配对包已生成，请在下方输入框中手动复制',
      })
    } catch (err) {
      const message = err instanceof Error ? err.message : '生成配对码失败'
      setError(message)
      showToast?.({ type: 'error', message })
    } finally {
      setBusy(false)
    }
  }

  const handleRevoke = async () => {
    if (busy) return
    if (!confirmRevoke) {
      setConfirmRevoke(true)
      return
    }
    setConfirmRevoke(false)
    setBusy(true)
    setError('')
    try {
      const res = await fetch('/api/agent/me/local-browser/revoke', {
        method: 'POST',
        headers: authHeaders(),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '解绑吊销设备失败'))
      }
      const next = (await res.json()) as LocalBrowserStatus
      setStatus(next)
      setPairingBundle('')
      setPairExpiresAt(0)
      setCopiedBundle(false)
      setShowPairingFlow(false)
      showToast?.({ type: 'success', message: '已吊销本机 Chrome 扩展授权并断开连接' })
    } catch (err) {
      const message = err instanceof Error ? err.message : '解绑吊销失败'
      setError(message)
      showToast?.({ type: 'error', message })
    } finally {
      setBusy(false)
    }
  }

  const handleSetPreference = async (nextPref: BrowserBackendPreference) => {
    if (busy || status?.preferred_backend === nextPref) return
    setBusy(true)
    setError('')
    try {
      const res = await fetch('/api/agent/me/local-browser/preference', {
        method: 'PUT',
        headers: {
          'Content-Type': 'application/json',
          ...(authHeaders() || {}),
        },
        body: JSON.stringify({ preferred_backend: nextPref }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '保存默认运行模式失败'))
      }
      const data = (await res.json()) as LocalBrowserStatus
      setStatus(data)
      showToast?.({ type: 'success', message: '已保存默认浏览器运行模式' })
    } catch (err) {
      const message = err instanceof Error ? err.message : '保存偏好失败'
      setError(message)
      showToast?.({ type: 'error', message })
    } finally {
      setBusy(false)
    }
  }

  const connected = Boolean(status?.connected)
  const paired = Boolean(status?.paired && status.device)
  const showSetup = !paired || !connected || showPairingFlow
  const currentPref: BrowserBackendPreference = status?.preferred_backend || 'auto'

  const statusMeta = connected
    ? {
        label: '已连接',
        dot: 'bg-emerald-500',
        cls: 'text-emerald-700 dark:text-emerald-300',
      }
    : paired
    ? {
        label: '已配对 · 离线',
        dot: 'bg-amber-500',
        cls: 'text-amber-700 dark:text-amber-300',
      }
    : {
        label: '未配对',
        dot: 'bg-slate-400',
        cls: 'text-slate-500 dark:text-slate-400',
      }

  return (
    <section
      data-testid="local-browser-bridge-card"
      className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-5 shadow-2xs space-y-4"
    >
      {/* 顶栏 */}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex items-start gap-3 min-w-0">
          <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border border-sky-200/80 bg-sky-50 text-sky-600 dark:border-sky-800/70 dark:bg-sky-950/50 dark:text-sky-400">
            <Globe className="h-5 w-5" />
          </div>
          <div className="min-w-0 space-y-0.5">
            <div className="flex flex-wrap items-center gap-2">
              <h4 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                本机 Chrome 扩展
              </h4>
              <span className="rounded bg-slate-100 dark:bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] text-slate-500 dark:text-slate-400">
                v{status?.device?.extension_version || status?.min_extension_version || '0.3.0'}
              </span>
              <span className={`inline-flex items-center gap-1.5 text-xs font-medium ${statusMeta.cls}`}>
                <span className={`h-1.5 w-1.5 rounded-full ${statusMeta.dot}`} />
                <span>{loading ? '检查中…' : statusMeta.label}</span>
              </span>
            </div>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              将本机 Chrome/Edge 安全接入 Nova Studio，复用已有登录态与内网访问；默认运行在专属任务标签页中，仅在你审批通过后才临时借用已有标签页（归还或停止绝不会关闭原页）。
            </p>
          </div>
        </div>

        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={refreshing || loading}
          onClick={() => void fetchStatus(false)}
          className="h-7 px-2.5 text-[11px] cursor-pointer shrink-0"
        >
          <RefreshCw className={`h-3 w-3 mr-1 ${refreshing ? 'animate-spin' : ''}`} />
          刷新状态
        </Button>
      </div>

      {error && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700 dark:border-rose-900/60 dark:bg-rose-950/40 dark:text-rose-300">
          {error}
        </div>
      )}

      {paired && status?.update_available && (
        <div
          data-testid="local-browser-update-banner"
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-200 bg-amber-50/90 px-3 py-2 text-xs text-amber-800 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-200"
        >
          <span className="min-w-0">
            检测到扩展版本较低（当前 v{status.device?.extension_version || '未知'}，建议升级至 v
            {status.recommended_extension_version || '0.3.0'}）；解压覆盖后在扩展管理页点击刷新即可。
          </span>
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={downloading || status?.extension_package_available === false}
            onClick={() => void handleDownloadZip()}
            className="h-7 px-2.5 text-[11px] border-amber-300 text-amber-900 hover:bg-amber-100 dark:border-amber-800 dark:text-amber-100 dark:hover:bg-amber-900/50 cursor-pointer shrink-0"
          >
            下载新版扩展 ZIP
          </Button>
        </div>
      )}

      {/* 6 格能力卡 */}
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
        {[
          { icon: Globe, label: '打开网页' },
          { icon: FileSearch, label: '读取页面' },
          { icon: MousePointerClick, label: '点击交互' },
          { icon: PenLine, label: '填写表单' },
          { icon: Keyboard, label: '按键滚动' },
          { icon: KeyRound, label: '复用登录态' },
        ].map(({ icon: Icon, label }) => (
          <div
            key={label}
            className="flex items-center gap-2 rounded-lg border border-slate-200/70 bg-slate-50/70 px-2.5 py-2 text-xs text-slate-700 dark:border-slate-800 dark:bg-slate-950/40 dark:text-slate-200"
          >
            <Icon className="h-3.5 w-3.5 shrink-0 text-sky-600 dark:text-sky-400" />
            <span className="truncate">{label}</span>
          </div>
        ))}
      </div>

      {/* 默认运行模式偏好 */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200/80 bg-slate-50/60 px-3 py-2.5 dark:border-slate-800 dark:bg-slate-950/30">
        <div className="space-y-0.5 min-w-0">
          <div className="text-xs font-medium text-slate-700 dark:text-slate-200">
            对话默认浏览器模式
          </div>
          <div className="text-[11px] text-slate-500 dark:text-slate-400">
            {PREF_OPTIONS.find((item) => item.value === currentPref)?.hint}
          </div>
        </div>
        <div className="inline-flex rounded-lg border border-slate-200 bg-white p-0.5 dark:border-slate-700 dark:bg-slate-900 shrink-0">
          {PREF_OPTIONS.map((opt) => {
            const active = currentPref === opt.value
            return (
              <button
                key={opt.value}
                type="button"
                disabled={busy || loading}
                aria-pressed={active}
                onClick={() => void handleSetPreference(opt.value)}
                className={`rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors cursor-pointer disabled:opacity-50 ${
                  active
                    ? 'bg-sky-600 text-white shadow-2xs'
                    : 'text-slate-600 hover:bg-slate-100 dark:text-slate-300 dark:hover:bg-slate-800'
                }`}
              >
                {opt.label}
              </button>
            )
          })}
        </div>
      </div>

      {/* 已配对设备栏 */}
      {paired && status?.device && (
        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-200/80 pt-3 dark:border-slate-800">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-600 dark:text-slate-300">
            <span className="font-medium text-slate-800 dark:text-slate-100">
              {status.device.label || '本机 Chrome'}
            </span>
            {status.device.browser_name && (
              <span className="text-slate-400">· {status.device.browser_name}</span>
            )}
            <span className="text-[11px] text-slate-500 font-mono">
              最近在线 {formatLastSeen(status.device.last_seen_at)}
            </span>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={busy}
              onClick={() => setShowPairingFlow((prev) => !prev)}
              className="h-7 px-2.5 text-[11px] cursor-pointer"
            >
              {showPairingFlow ? '收起配对向导' : '更换/重新配对'}
            </Button>
            {confirmRevoke ? (
              <div className="inline-flex items-center gap-1 rounded-md border border-rose-300 bg-rose-50 px-2 py-0.5 dark:border-rose-800 dark:bg-rose-950/60">
                <span className="text-[11px] text-rose-700 dark:text-rose-300">确认吊销？</span>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleRevoke()}
                  className="rounded bg-rose-600 px-1.5 py-0.5 text-[11px] font-medium text-white hover:bg-rose-700 cursor-pointer disabled:opacity-50"
                >
                  吊销
                </button>
                <button
                  type="button"
                  onClick={() => setConfirmRevoke(false)}
                  className="rounded px-1.5 py-0.5 text-[11px] text-slate-600 hover:bg-slate-200/70 dark:text-slate-300 dark:hover:bg-slate-800 cursor-pointer"
                >
                  取消
                </button>
              </div>
            ) : (
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={busy}
                onClick={() => void handleRevoke()}
                className="h-7 px-2.5 text-[11px] text-rose-600 border-rose-200 hover:bg-rose-50 dark:text-rose-300 dark:border-rose-800/70 dark:hover:bg-rose-950/40 cursor-pointer"
              >
                <Unplug className="h-3 w-3 mr-1" />
                解绑吊销
              </Button>
            )}
          </div>
        </div>
      )}

      {/* 两步配对引导 */}
      {showSetup && (
        <ol className="space-y-3 border-t border-slate-200/80 pt-3 dark:border-slate-800">
          <li className="flex flex-wrap items-start justify-between gap-3">
            <div className="flex items-start gap-2.5 min-w-0 flex-1">
              <span className="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-md bg-slate-100 text-[11px] font-semibold text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                1
              </span>
              <div className="space-y-1 min-w-0">
                <div className="text-xs font-medium text-slate-800 dark:text-slate-100">
                  下载并加载 Nova Browser Bridge 扩展
                </div>
                <button
                  type="button"
                  onClick={() => setShowInstallGuide((prev) => !prev)}
                  className="inline-flex items-center gap-1 text-[11px] text-slate-500 hover:text-slate-800 dark:hover:text-slate-200 cursor-pointer"
                >
                  <span>查看 3 步安装说明</span>
                  {showInstallGuide ? (
                    <ChevronUp className="h-3 w-3" />
                  ) : (
                    <ChevronDown className="h-3 w-3" />
                  )}
                </button>
                {showInstallGuide && (
                  <p className="rounded-lg border-l-2 border-sky-300 bg-slate-50/80 px-2.5 py-1.5 text-[11px] leading-relaxed text-slate-600 dark:border-sky-700 dark:bg-slate-950/40 dark:text-slate-300">
                    解压 zip → 打开 <code className="font-mono">chrome://extensions</code>（或{' '}
                    <code className="font-mono">edge://extensions</code>）→ 开启右上角「开发者模式」→ 点击「加载已解压的扩展程序」并选择解压目录。
                  </p>
                )}
              </div>
            </div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={downloading || status?.extension_package_available === false}
              onClick={() => void handleDownloadZip()}
              className="h-7 px-2.5 text-[11px] cursor-pointer shrink-0"
            >
              {downloading ? (
                <Loader2 className="h-3 w-3 mr-1 animate-spin" />
              ) : (
                <Download className="h-3 w-3 mr-1" />
              )}
              {status?.extension_package_available === false ? '扩展包暂未就绪' : '下载扩展 (.zip)'}
            </Button>
          </li>

          <li className="flex flex-wrap items-start justify-between gap-3">
            <div className="flex items-start gap-2.5 min-w-0 flex-1">
              <span className="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-md bg-slate-100 text-[11px] font-semibold text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                2
              </span>
              <div className="space-y-0.5 min-w-0">
                <div className="text-xs font-medium text-slate-800 dark:text-slate-100">
                  生成一次性配对包并粘贴到扩展弹窗
                </div>
                <p className="text-[11px] text-slate-500 dark:text-slate-400">
                  配对码 5 分钟内有效且仅可使用一次；重新配对会自动吊销旧设备令牌。
                </p>
              </div>
            </div>
            <Button
              type="button"
              size="sm"
              disabled={busy}
              onClick={() => void handleGeneratePair()}
              className="h-7 px-2.5 text-[11px] bg-sky-600 hover:bg-sky-500 text-white cursor-pointer shrink-0"
            >
              {busy ? (
                <Loader2 className="h-3 w-3 mr-1 animate-spin" />
              ) : (
                <Copy className="h-3 w-3 mr-1" />
              )}
              {copiedBundle ? '再次复制配对包' : '生成并复制配对包'}
            </Button>
          </li>
        </ol>
      )}

      {/* 配对包就绪反馈 */}
      {pairingBundle && (
        <div
          role="status"
          className="space-y-2 rounded-lg border border-emerald-200/80 bg-emerald-50/70 p-3 text-xs dark:border-emerald-800/70 dark:bg-emerald-950/35"
        >
          <div className="flex flex-wrap items-center justify-between gap-2 text-emerald-800 dark:text-emerald-200">
            <span className="inline-flex items-center gap-1.5 font-medium">
              <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
              {copiedBundle
                ? '配对包已复制到剪贴板，请粘贴进浏览器扩展弹窗'
                : '配对包已生成，请选中下方内容手动复制'}
            </span>
            <span className="font-mono text-[11px]">剩余 {remainingSeconds}s</span>
          </div>
          <input
            type="text"
            readOnly
            aria-label="一次性配对包"
            value={pairingBundle}
            onFocus={(e) => e.currentTarget.select()}
            className="w-full rounded-md border border-emerald-200 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-700 dark:border-emerald-800 dark:bg-slate-900 dark:text-slate-200"
          />
        </div>
      )}
    </section>
  )
}
