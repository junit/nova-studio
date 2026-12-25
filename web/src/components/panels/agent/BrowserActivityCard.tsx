import { useState } from 'react'
import {
  Camera,
  ChevronDown,
  ChevronRight,
  Download,
  Globe,
  Monitor,
  ShieldAlert,
  XCircle,
} from 'lucide-react'
import { AuthenticatedImage } from '@/components/common/AuthenticatedImage'
import type { BrowserEventItem } from './types'

interface BrowserActivityCardProps {
  events?: BrowserEventItem[]
  activeBotId?: string
  isStreaming?: boolean
  activeLiveSessionId?: string
  onPreviewImage?: (image: { url: string; name: string }) => void
  onOpenLiveDesktop?: (sessionId: string) => void
}

const ACTION_LABELS: Record<string, string> = {
  browser_open: '打开网页',
  browser_snapshot: '页面快照',
  browser_screenshot: '页面截图',
  browser_click: '点击元素',
  browser_type: '输入文本',
  browser_download: '隔离下载',
  browser_request_help: '请求人工协助',
  browser_console: '控制台日志',
  browser_network: '网络请求日志',
  browser_close: '关闭会话',
}

function extractHost(rawUrl?: string): string {
  if (!rawUrl) return ''
  try {
    return new URL(rawUrl).hostname
  } catch {
    return rawUrl.slice(0, 40)
  }
}

export function BrowserActivityCard({
  events,
  activeBotId,
  isStreaming = false,
  activeLiveSessionId,
  onPreviewImage,
  onOpenLiveDesktop,
}: BrowserActivityCardProps) {
  const [userToggled, setUserToggled] = useState<boolean | null>(null)

  if (!events || events.length === 0) {
    return null
  }

  const expanded = userToggled !== null ? userToggled : isStreaming
  const latestWithUrl = [...events].reverse().find((ev) => ev.url)
  const latestHost = extractHost(latestWithUrl?.url)
  const latestLiveSessionId = [...events].reverse().find((ev) => ev.live_session_id)?.live_session_id || ''
  const isClosed = events.some((ev) => ev.closed)
  const blockedCount = events.filter((ev) => ev.blocked || ev.status === 'error').length
  const quarantineCount = events.filter((ev) => Boolean(ev.quarantine_id)).length

  return (
    <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50/80 dark:bg-slate-950/60 overflow-hidden text-xs">
      <button
        type="button"
        onClick={() => setUserToggled(!expanded)}
        className="w-full px-3 py-2 flex items-center justify-between gap-2 text-left hover:bg-slate-100/80 dark:hover:bg-slate-900/70 transition-colors cursor-pointer"
      >
        <div className="flex items-center gap-2 min-w-0 flex-1">
          {expanded ? (
            <ChevronDown className="h-3.5 w-3.5 text-slate-400 shrink-0" />
          ) : (
            <ChevronRight className="h-3.5 w-3.5 text-slate-400 shrink-0" />
          )}
          <Globe className="h-3.5 w-3.5 text-sky-600 dark:text-sky-400 shrink-0" />
          <span className="font-semibold text-slate-700 dark:text-slate-200 shrink-0">
            浏览器沙箱轨迹
          </span>
          <span className="text-[10px] font-mono text-slate-400 shrink-0">
            {events.length} 步
          </span>
          {latestHost && (
            <span
              className="px-1.5 py-0.5 rounded-md bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 text-[10px] font-mono text-slate-600 dark:text-slate-300 truncate max-w-[200px]"
              title={latestWithUrl?.url}
            >
              {latestHost}
            </span>
          )}
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {!isClosed && latestLiveSessionId && onOpenLiveDesktop && (isStreaming || latestLiveSessionId === activeLiveSessionId) && (
            <span
              role="button"
              tabIndex={0}
              onClick={(e) => {
                e.stopPropagation()
                onOpenLiveDesktop(latestLiveSessionId)
              }}
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault()
                  e.stopPropagation()
                  onOpenLiveDesktop(latestLiveSessionId)
                }
              }}
              className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-sky-600 hover:bg-sky-500 text-white text-[10px] font-medium cursor-pointer transition-colors"
              title="打开隔离浏览器实时桌面并按需接管操控"
            >
              <Monitor className="h-3 w-3" />
              <span>实时桌面</span>
            </span>
          )}
          {blockedCount > 0 && (
            <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md bg-amber-50 dark:bg-amber-950/60 border border-amber-200 dark:border-amber-800 text-[10px] text-amber-700 dark:text-amber-300">
              <ShieldAlert className="h-3 w-3" />
              <span>拦截 {blockedCount}</span>
            </span>
          )}
          {quarantineCount > 0 && (
            <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md bg-indigo-50 dark:bg-indigo-950/60 border border-indigo-200 dark:border-indigo-800 text-[10px] text-indigo-700 dark:text-indigo-300">
              <Download className="h-3 w-3" />
              <span>隔离区 {quarantineCount}</span>
            </span>
          )}
        </div>
      </button>

      {expanded && (
        <div className="px-3 pb-2.5 pt-1 border-t border-slate-200/70 dark:border-slate-800/80 space-y-2">
          {events.map((ev, idx) => {
            const label = ACTION_LABELS[ev.action] || ev.action
            const isBlocked = Boolean(ev.blocked)
            const isError = ev.status === 'error'
            const screenshotUrl =
              ev.screenshot_file && activeBotId
                ? `/api/agent/bots/${encodeURIComponent(activeBotId)}/files/${encodeURIComponent(ev.screenshot_file)}`
                : ''

            return (
              <div
                key={`${ev.step ?? idx}-${ev.action}-${idx}`}
                className="flex items-start justify-between gap-2.5 p-2 rounded-lg bg-white dark:bg-slate-900 border border-slate-200/80 dark:border-slate-800/80"
              >
                <div className="min-w-0 flex-1 space-y-0.5">
                  <div className="flex items-center flex-wrap gap-1.5">
                    {typeof ev.step === 'number' && (
                      <span className="text-[10px] font-mono text-slate-400">#{ev.step}</span>
                    )}
                    <span className="text-[11px] font-semibold text-slate-700 dark:text-slate-200">
                      {label}
                    </span>
                    {isBlocked && (
                      <span className="inline-flex items-center gap-0.5 px-1.5 py-0.2 rounded bg-amber-50 dark:bg-amber-950/60 border border-amber-200 dark:border-amber-800 text-[10px] text-amber-700 dark:text-amber-300">
                        <ShieldAlert className="h-2.5 w-2.5" />
                        <span>已拦截</span>
                      </span>
                    )}
                    {isError && !isBlocked && (
                      <span className="inline-flex items-center gap-0.5 px-1.5 py-0.2 rounded bg-rose-50 dark:bg-rose-950/60 border border-rose-200 dark:border-rose-800 text-[10px] text-rose-700 dark:text-rose-300">
                        <XCircle className="h-2.5 w-2.5" />
                        <span>异常</span>
                      </span>
                    )}
                    {ev.quarantine_id && (
                      <span className="inline-flex items-center gap-0.5 px-1.5 py-0.2 rounded bg-indigo-50 dark:bg-indigo-950/60 border border-indigo-200 dark:border-indigo-800 text-[10px] font-mono text-indigo-700 dark:text-indigo-300">
                        <Download className="h-2.5 w-2.5" />
                        <span>{ev.quarantine_id}</span>
                      </span>
                    )}
                  </div>
                  {(ev.title || ev.url) && (
                    <div
                      className="text-[10px] text-slate-500 dark:text-slate-400 truncate font-mono"
                      title={ev.url || ev.title}
                    >
                      {ev.title ? `${ev.title} · ` : ''}
                      {ev.url}
                    </div>
                  )}
                  {ev.error && (
                    <div className="text-[10px] text-rose-600 dark:text-rose-400 break-all">
                      {ev.error}
                    </div>
                  )}
                </div>

                {screenshotUrl && (
                  <button
                    type="button"
                    onClick={() =>
                      onPreviewImage?.({
                        url: screenshotUrl,
                        name: ev.screenshot_file || '浏览器截图',
                      })
                    }
                    className="relative shrink-0 rounded-md overflow-hidden border border-slate-200 dark:border-slate-700 hover:border-sky-400 transition-colors cursor-pointer group"
                    title="点击放大查看浏览器截图"
                  >
                    <AuthenticatedImage
                      src={screenshotUrl}
                      alt={ev.screenshot_file || '浏览器截图'}
                      className="w-16 h-10 object-cover bg-slate-100 dark:bg-slate-800"
                    />
                    <span className="absolute bottom-0.5 right-0.5 p-0.5 rounded bg-black/50 text-white opacity-80 group-hover:opacity-100">
                      <Camera className="h-2.5 w-2.5" />
                    </span>
                  </button>
                )}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
