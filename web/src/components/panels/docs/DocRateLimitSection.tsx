import React from 'react'
import {
  Activity,
  ArrowDown,
  Box,
  Calendar,
  Clock,
  Copy,
  Info,
  MessageSquare,
  Sliders,
  Zap,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import type { ParsedRateLimitSpec } from './types'

const getMetricIcon = (label: string, value: string) => {
  if (/频率|QPS|次\/秒|次\/s|续流/i.test(label) || /次\/秒|QPS/i.test(value)) {
    return { icon: Zap, color: 'text-amber-500', hint: '请求并发频控' }
  }
  if (/条数|消息|分/i.test(label) || /条\/分/i.test(value)) {
    return { icon: MessageSquare, color: 'text-blue-500', hint: '按接收人数计算' }
  }
  if (/累计|天|日/i.test(label) || /条\/天|次\/日|次\/天/i.test(value)) {
    return { icon: Calendar, color: 'text-purple-500', hint: '每日累计配额' }
  }
  if (/大小|报文|包/i.test(label) || /KB|MB/i.test(value)) {
    return { icon: Box, color: 'text-emerald-500', hint: '单包报文上限' }
  }
  if (/间隔|超时|缓冲/i.test(label) || /秒|s|ms/i.test(value)) {
    return { icon: Clock, color: 'text-indigo-500', hint: '时效与间隔约束' }
  }
  return { icon: Activity, color: 'text-slate-500', hint: '技术规格约束' }
}

interface DocRateLimitBadgeProps {
  parsedRateLimit: ParsedRateLimitSpec
  showSimpleNotice: boolean
  onToggleSimpleNotice: () => void
}

export const DocRateLimitBadge: React.FC<DocRateLimitBadgeProps> = ({
  parsedRateLimit,
  showSimpleNotice,
  onToggleSimpleNotice,
}) => (
  <div
    className="flex items-center gap-1.5 text-slate-700 dark:text-slate-300 bg-slate-100/80 dark:bg-slate-800/80 px-2 py-0.5 rounded border border-slate-200 dark:border-slate-700 font-sans text-[11px]"
    title={parsedRateLimit.raw}
  >
    <Zap className="h-3 w-3 text-amber-500 shrink-0" />
    <span className="text-slate-500 dark:text-slate-400">调用频控:</span>
    <span className="font-mono font-bold text-slate-900 dark:text-slate-100">
      {parsedRateLimit.coreBadge}
    </span>
    {parsedRateLimit.recommendedInterval && (
      <span className="hidden sm:inline-flex items-center text-[10px] text-emerald-700 dark:text-emerald-400 bg-emerald-50 dark:bg-emerald-950/60 border border-emerald-200 dark:border-emerald-800/80 px-1 py-0.2 rounded font-mono font-medium">
        安全间隔 {parsedRateLimit.recommendedInterval}
      </span>
    )}
    {parsedRateLimit.isRichSpec ? (
      <button
        type="button"
        onClick={() => {
          const el = document.getElementById('rate-limit-specs')
          if (el) el.scrollIntoView({ behavior: 'smooth' })
        }}
        className="text-[10px] text-blue-600 dark:text-blue-400 hover:text-blue-700 dark:hover:text-blue-300 bg-blue-50 dark:bg-blue-950/60 border border-blue-200 dark:border-blue-800/80 px-1.5 py-0.2 rounded font-medium flex items-center gap-0.5 cursor-pointer ml-0.5"
      >
        <span>多维配额</span>
        <ArrowDown className="h-2.5 w-2.5" />
      </button>
    ) : parsedRateLimit.notices.length > 0 ? (
      <button
        type="button"
        onClick={onToggleSimpleNotice}
        className="text-[10px] text-slate-500 hover:text-blue-600 dark:text-slate-400 dark:hover:text-blue-400 underline cursor-pointer ml-1"
        title="点击查看调频与计费说明"
      >
        {showSimpleNotice ? '收起说明' : '调频/计费说明'}
      </button>
    ) : null}
  </div>
)

interface DocRateLimitPanelProps {
  apiName: string
  parsedRateLimit: ParsedRateLimitSpec
  onCopy: (text: string, label: string) => void
}

export const DocRateLimitPanel: React.FC<DocRateLimitPanelProps> = ({
  apiName,
  parsedRateLimit,
  onCopy,
}) => (
  <div
    id="rate-limit-specs"
    className="rounded-xl border border-slate-200/90 dark:border-slate-800 bg-gradient-to-b from-slate-50/70 to-slate-50/20 dark:from-slate-900/60 dark:to-slate-900/20 p-4 space-y-3.5 shadow-2xs"
  >
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div className="flex items-center gap-2">
        <div className="flex h-6 w-6 items-center justify-center rounded-lg bg-blue-100 dark:bg-blue-900/50 text-blue-600 dark:text-blue-400">
          <Sliders className="h-3.5 w-3.5" />
        </div>
        <div>
          <h4 className="font-bold text-xs text-slate-900 dark:text-slate-100">
            接口调用规格与配额规范
          </h4>
          <p className="text-[10px] text-slate-400 dark:text-slate-500">
            官方技术指标与多维度并发限额
          </p>
        </div>
      </div>
      <div className="flex items-center gap-1.5">
        <Badge
          variant="outline"
          className="bg-white dark:bg-slate-850 text-slate-700 dark:text-slate-300 border-slate-200 dark:border-slate-700 font-mono text-[10px]"
        >
          基准频控: {parsedRateLimit.coreBadge}
        </Badge>
        {parsedRateLimit.recommendedInterval && (
          <Badge
            variant="outline"
            className="bg-emerald-50 dark:bg-emerald-950/50 text-emerald-700 dark:text-emerald-400 border-emerald-200 dark:border-emerald-800 font-mono text-[10px]"
          >
            并发建议: {parsedRateLimit.recommendedInterval}
          </Badge>
        )}
        <Button
          size="sm"
          variant="ghost"
          onClick={() => {
            const tip = `接口「${apiName}」基准频控为 ${parsedRateLimit.coreBadge}，推荐调用安全间隔为 ${
              parsedRateLimit.recommendedInterval || '≥ 200ms'
            }。`
            onCopy(tip, '并发配置建议')
          }}
          className="h-6 px-2 text-[10px] text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200 cursor-pointer gap-1"
          title="复制并发安全建议到剪贴板"
        >
          <Copy className="h-2.5 w-2.5" />
          <span>复制建议</span>
        </Button>
      </div>
    </div>

    {parsedRateLimit.metrics.length > 0 && (
      <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-2.5">
        {parsedRateLimit.metrics.map((m, idx) => {
          const iconInfo = getMetricIcon(m.label, m.value)
          const IconComp = iconInfo.icon
          return (
            <div
              key={idx}
              className="rounded-lg bg-white dark:bg-slate-850 border border-slate-200/80 dark:border-slate-800 p-2.5 flex flex-col justify-between shadow-2xs hover:border-slate-300 dark:hover:border-slate-700 transition-colors"
            >
              <div className="flex items-center justify-between gap-1 text-[10px] text-slate-500 dark:text-slate-400">
                <span className="font-medium truncate">{m.label}</span>
                <IconComp className={`h-3 w-3 ${iconInfo.color} shrink-0`} />
              </div>
              <div className="mt-1.5">
                <div className="text-xs font-mono font-bold text-slate-900 dark:text-slate-100">
                  {m.value}
                </div>
                {iconInfo.hint && (
                  <div className="text-[9px] text-slate-400 dark:text-slate-500 mt-0.5 truncate">
                    {iconInfo.hint}
                  </div>
                )}
              </div>
            </div>
          )
        })}
      </div>
    )}

    {parsedRateLimit.rules.length > 0 && (
      <div className="space-y-1.5 text-[11px] text-slate-700 dark:text-slate-300 bg-white/70 dark:bg-slate-850/60 p-3 rounded-lg border border-slate-200/60 dark:border-slate-800/60">
        <div className="text-[10px] font-semibold text-slate-500 dark:text-slate-400 uppercase tracking-wider mb-1">
          业务约束与流控规则
        </div>
        {parsedRateLimit.rules.map((rule, idx) => (
          <div key={idx} className="flex items-start gap-2">
            <span className="text-blue-500 font-bold shrink-0 mt-0.5">•</span>
            <span className="leading-relaxed">{rule}</span>
          </div>
        ))}
      </div>
    )}

    {parsedRateLimit.notices.length > 0 && (
      <div className="rounded-lg bg-blue-50/60 dark:bg-blue-950/30 border border-blue-200/70 dark:border-blue-900/60 p-2.5 space-y-1 text-[11px] text-slate-700 dark:text-slate-300">
        <div className="flex items-center gap-1.5 font-bold text-blue-950 dark:text-blue-200 text-[11px]">
          <Info className="h-3 w-3 text-blue-600 dark:text-blue-400 shrink-0" />
          <span>注意事项与配额调整说明</span>
        </div>
        <ul className="list-disc list-inside space-y-0.5 pl-1 text-[11px] text-slate-600 dark:text-slate-400">
          {parsedRateLimit.notices.map((n, idx) => (
            <li key={idx} className="leading-relaxed">
              {n}
            </li>
          ))}
        </ul>
      </div>
    )}
  </div>
)
