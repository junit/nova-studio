import React, { useState } from 'react'
import { Pencil, Plus } from 'lucide-react'
import { OpenApiEndpointTree } from '@/components/panels/OpenApiEndpointTree'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { extractApiError } from '@/lib/http'
import type { CustomEndpointDraft } from '../connect/types'
import type { UnifiedConfigService } from './unifiedTypes'

type AccessLevel = 'read' | 'write' | 'high_risk'

interface ServiceEndpointsTabProps {
  service: UnifiedConfigService
  onRefresh: () => Promise<void>
  onEditCustom: (serviceId: string) => Promise<void>
  setBanner: (b: { type: 'success' | 'error'; message: string } | null) => void
  showToast: (t: { type: 'success' | 'info' | 'warning' | 'error'; message: string }) => void
}

export const ServiceEndpointsTab: React.FC<ServiceEndpointsTabProps> = ({
  service,
  onRefresh,
  onEditCustom,
  setBanner,
  showToast,
}) => {
  const sid = service.service_id
  const [isBatchUpdating, setIsBatchUpdating] = useState(false)
  const [appendOpen, setAppendOpen] = useState(false)
  const [appendMode, setAppendMode] = useState<'paste' | 'manual'>('paste')
  const [appendRawText, setAppendRawText] = useState('')
  const [appendManual, setAppendManual] = useState<CustomEndpointDraft>({
    name: '',
    action: '',
    http_method: 'POST',
    path_template: '/',
  })
  const [isAppending, setIsAppending] = useState(false)

  const handleChangeRisk = async (apiId: string, level: AccessLevel) => {
    try {
      const res = await fetch(`/api/config/services/${encodeURIComponent(sid)}/risk`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ api_id: apiId, access_level: level }),
      })
      if (!res.ok) throw new Error(await extractApiError(res, '更新风控级别失败'))
      showToast({ type: 'success', message: '已更新接口风控级别' })
      await onRefresh()
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '更新风控级别失败' })
    }
  }

  const handleBatchRisk = async (apiIds: string[], level: AccessLevel) => {
    if (!apiIds.length) return
    setIsBatchUpdating(true)
    try {
      const res = await fetch(`/api/config/services/${encodeURIComponent(sid)}/risk/batch`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ api_ids: apiIds, access_level: level }),
      })
      if (!res.ok) throw new Error(await extractApiError(res, '批量更新风控级别失败'))
      showToast({ type: 'success', message: `已批量调整 ${apiIds.length} 个接口风控级别` })
      await onRefresh()
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '批量更新失败' })
    } finally {
      setIsBatchUpdating(false)
    }
  }

  const handleAppendSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setIsAppending(true)
    setBanner(null)
    try {
      const body =
        appendMode === 'paste'
          ? { raw_content: appendRawText.trim() }
          : { endpoints: [appendManual] }
      const res = await fetch(`/api/config/services/${encodeURIComponent(sid)}/endpoints/append`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      const json = await res.json().catch(() => ({}))
      if (!res.ok || json.status !== 'success') throw new Error(json.detail || '追加接口失败')
      showToast({ type: 'success', message: `已追加 ${json.added_or_updated || 1} 个接口` })
      setAppendOpen(false)
      setAppendRawText('')
      setAppendManual({ name: '', action: '', http_method: 'POST', path_template: '/' })
      await onRefresh()
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '追加接口失败' })
    } finally {
      setIsAppending(false)
    }
  }

  return (
    <Card className="border-slate-200/80 dark:border-slate-800">
      <CardHeader className="pb-3 pt-4 px-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <CardTitle className="text-sm font-bold">接口与风控策略</CardTitle>
            <CardDescription className="text-xs">
              {service.supports_risk_override
                ? '可统一搜索、按分组筛选，并逐条或批量调整只读 / 写操作 / 高危审批级别（AI Agent 与 MCP 实时生效）'
                : '内置云服务接口由「安全策略」中心统一管控，此处供检索预览'}
            </CardDescription>
          </div>
          {service.supports_custom_endpoints && (
            <div className="flex items-center gap-2">
              <Button type="button" size="sm" variant="outline" onClick={() => setAppendOpen((v) => !v)} className="h-7 text-xs gap-1 cursor-pointer">
                <Plus className="h-3 w-3" />快速追加接口
              </Button>
              <Button type="button" size="sm" onClick={() => void onEditCustom(sid)} className="h-7 text-xs gap-1 cursor-pointer">
                <Pencil className="h-3 w-3" />编辑完整参数
              </Button>
            </div>
          )}
        </div>
      </CardHeader>
      <CardContent className="px-4 pb-4 space-y-3">
        {appendOpen && service.supports_custom_endpoints && (
          <form onSubmit={handleAppendSubmit} className="rounded-xl border border-indigo-200 dark:border-indigo-900 bg-indigo-50/40 dark:bg-indigo-950/20 p-3 space-y-2.5">
            <div className="flex items-center gap-1.5">
              <button type="button" onClick={() => setAppendMode('paste')} className={`px-2 py-0.5 rounded text-[11px] border cursor-pointer ${appendMode === 'paste' ? 'bg-indigo-600 text-white border-indigo-600' : 'bg-white dark:bg-slate-900 border-slate-200 dark:border-slate-700'}`}>
                粘贴 cURL / 文档片段
              </button>
              <button type="button" onClick={() => setAppendMode('manual')} className={`px-2 py-0.5 rounded text-[11px] border cursor-pointer ${appendMode === 'manual' ? 'bg-indigo-600 text-white border-indigo-600' : 'bg-white dark:bg-slate-900 border-slate-200 dark:border-slate-700'}`}>
                手动填一条
              </button>
            </div>
            {appendMode === 'paste' ? (
              <textarea rows={3} value={appendRawText} onChange={(e) => setAppendRawText(e.target.value)} placeholder="粘贴 curl -X POST ... 或 OpenAPI/Swagger 片段" className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-2 text-xs font-mono" />
            ) : (
              <div className="grid grid-cols-1 sm:grid-cols-4 gap-2">
                <Input value={appendManual.name} onChange={(e) => setAppendManual({ ...appendManual, name: e.target.value })} placeholder="接口中文名" className="h-8 text-xs" />
                <Input value={appendManual.action} onChange={(e) => setAppendManual({ ...appendManual, action: e.target.value })} placeholder="Action / 标识" className="h-8 text-xs font-mono" />
                <select value={appendManual.http_method} onChange={(e) => setAppendManual({ ...appendManual, http_method: e.target.value })} className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs font-mono">
                  {['POST', 'GET', 'PUT', 'DELETE'].map((m) => <option key={m} value={m}>{m}</option>)}
                </select>
                <Input value={appendManual.path_template} onChange={(e) => setAppendManual({ ...appendManual, path_template: e.target.value })} placeholder="/v1/path" className="h-8 text-xs font-mono" />
              </div>
            )}
            <div className="flex justify-end">
              <Button type="submit" size="sm" disabled={isAppending} className="h-7 text-xs cursor-pointer">
                {isAppending ? '追加中...' : '确认追加'}
              </Button>
            </div>
          </form>
        )}

        <OpenApiEndpointTree
          endpoints={service.endpoints || []}
          mode={service.supports_risk_override ? 'manage' : 'preview'}
          maxHeightClass="max-h-[520px]"
          isBatchUpdating={isBatchUpdating}
          onChangeEndpointRisk={service.supports_risk_override ? (apiId, level) => void handleChangeRisk(apiId, level) : undefined}
          onBatchChangeRisk={service.supports_risk_override ? (apiIds, level) => void handleBatchRisk(apiIds, level) : undefined}
        />
      </CardContent>
    </Card>
  )
}
