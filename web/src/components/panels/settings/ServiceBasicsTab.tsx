import React, { useEffect, useState } from 'react'
import { Save, Wifi } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { extractApiError } from '@/lib/http'
import { formatSummaryFieldsText, parseSummaryFieldsText } from '../connect/types'
import type { UnifiedConfigService } from './unifiedTypes'

function parseTags(raw: string): string[] {
  const parts = raw
    .split(/[,，]+/)
    .map((s) => s.trim().slice(0, 24))
    .filter(Boolean)
  const seen = new Set<string>()
  const out: string[] = []
  for (const p of parts) {
    const k = p.toLowerCase()
    if (seen.has(k)) continue
    seen.add(k)
    out.push(p)
    if (out.length >= 10) break
  }
  return out
}

interface ServiceBasicsTabProps {
  service: UnifiedConfigService
  onRefresh: () => Promise<void>
  onRequestDelete: () => void
  onOpenNetworkSettings: () => void
  setBanner: (b: { type: 'success' | 'error'; message: string } | null) => void
  showToast: (t: { type: 'success' | 'info' | 'warning' | 'error'; message: string }) => void
}

export const ServiceBasicsTab: React.FC<ServiceBasicsTabProps> = ({
  service,
  onRefresh,
  onRequestDelete,
  onOpenNetworkSettings,
  setBanner,
  showToast,
}) => {
  const [group, setGroup] = useState(service.business_group || '')
  const [tagsText, setTagsText] = useState((service.tags || []).join(', '))
  const [summaryText, setSummaryText] = useState(formatSummaryFieldsText(service.summary_fields))
  const [isSaving, setIsSaving] = useState(false)

  useEffect(() => {
    setGroup(service.business_group || '')
    setTagsText((service.tags || []).join(', '))
    setSummaryText(formatSummaryFieldsText(service.summary_fields))
  }, [service.service_id, service.business_group, service.tags, service.summary_fields])

  const handleSave = async () => {
    setIsSaving(true)
    setBanner(null)
    try {
      const res = await fetch(`/api/config/services/${encodeURIComponent(service.service_id)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          business_group: group.trim(),
          tags: parseTags(tagsText),
          summary_fields: parseSummaryFieldsText(summaryText),
        }),
      })
      if (!res.ok) throw new Error(await extractApiError(res, '保存基本信息失败'))
      showToast({ type: 'success', message: '已保存服务基本信息与审批摘要字段' })
      setBanner({ type: 'success', message: '已更新业务分组、标签与高危审批摘要字段。' })
      await onRefresh()
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '保存失败' })
    } finally {
      setIsSaving(false)
    }
  }

  return (
    <div className="space-y-4">
      <Card className="border-slate-200/80 dark:border-slate-800">
        <CardHeader className="pb-3 pt-4 px-5">
          <CardTitle className="text-sm font-bold">基本信息与审批摘要</CardTitle>
          <CardDescription className="text-xs">
            所有服务统一支持业务分组、标签归类与 AI 智能体高危审批卡片摘要字段配置
          </CardDescription>
        </CardHeader>
        <CardContent className="px-5 pb-5 space-y-4">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
            <div className="space-y-1">
              <label className="text-xs font-semibold">业务分组</label>
              <Input value={group} onChange={(e) => setGroup(e.target.value)} placeholder="如：核心通信 / 交易平台 / 内部工具" className="text-xs" />
            </div>
            <div className="space-y-1">
              <label className="text-xs font-semibold">标签（逗号分隔，最多 10 个）</label>
              <Input value={tagsText} onChange={(e) => setTagsText(e.target.value)} placeholder="如：prod, crm, v3" className="text-xs" />
            </div>
          </div>

          <div className="space-y-1">
            <label className="text-xs font-semibold">高危审批摘要字段（AI Agent 审批卡片展示）</label>
            <Input value={summaryText} onChange={(e) => setSummaryText(e.target.value)} placeholder="OrderId:订单号, Amount:金额, userid:成员账号" className="text-xs font-mono" />
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs pt-1">
            <div className="rounded-lg border border-slate-200 dark:border-slate-800 px-3 py-2">
              <span className="text-[11px] text-slate-400">服务标识</span>
              <div className="font-mono font-semibold mt-0.5">{service.service_id}</div>
            </div>
            <div className="rounded-lg border border-slate-200 dark:border-slate-800 px-3 py-2">
              <span className="text-[11px] text-slate-400">协议驱动 / 厂商</span>
              <div className="font-mono font-semibold mt-0.5">
                {service.protocol_id}
                {service.provider ? ` · ${service.provider}` : ''}
              </div>
            </div>
          </div>

          {service.spec_url && (
            <div className="space-y-1">
              <label className="text-xs font-semibold text-slate-500">同步文档地址</label>
              <div className="rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-950 px-3 py-2 text-xs font-mono truncate">
                {service.spec_url}
              </div>
            </div>
          )}

          <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
            <Button type="button" size="sm" variant="outline" onClick={onOpenNetworkSettings} className="h-8 text-xs gap-1.5 cursor-pointer">
              <Wifi className="h-3.5 w-3.5" />网络代理设置
            </Button>
            <Button type="button" size="sm" disabled={isSaving} onClick={() => void handleSave()} className="h-8 gap-1.5 text-xs bg-blue-600 hover:bg-blue-700 text-white cursor-pointer">
              <Save className="h-3.5 w-3.5" />
              <span>{isSaving ? '保存中...' : '保存基本信息'}</span>
            </Button>
          </div>
        </CardContent>
      </Card>

      {!service.is_builtin && (
        <div className="rounded-xl border border-rose-200/70 dark:border-rose-900/50 bg-rose-50/40 dark:bg-rose-950/20 px-4 py-3 flex items-center justify-between gap-2 text-xs">
          <span className="text-rose-800 dark:text-rose-300">删除服务将同步清除其接口目录与全部加密环境凭据</span>
          <Button type="button" size="sm" variant="outline" onClick={onRequestDelete} className="h-7 text-xs text-rose-600 border-rose-300 cursor-pointer">
            删除服务
          </Button>
        </div>
      )}
    </div>
  )
}
