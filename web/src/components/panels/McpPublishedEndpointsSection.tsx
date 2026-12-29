import { useCallback, useEffect, useState } from 'react'
import { Check, Copy, Edit3, Loader2, Plus, RefreshCw, Route, Trash2, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { copyText } from '@/lib/clipboard'
import { extractApiError } from '@/lib/http'
import {
  validatePublishedEndpointDraft,
  type PublishedMcpEndpoint,
} from '@/lib/mcp-endpoints'

interface DraftState {
  isNew: boolean
  slug: string
  name: string
  description: string
  enabled: boolean
  mode: 'readonly' | 'standard' | 'full'
  allowedServices: string
  allowApis: string
  denyApis: string
  requireApiKey: boolean
  allowedApiKeyIds: string
  allowedSubjects: string
  dryRunOnly: boolean
}

const EMPTY_DRAFT: DraftState = {
  isNew: true,
  slug: '',
  name: '',
  description: '',
  enabled: true,
  mode: 'readonly',
  allowedServices: '',
  allowApis: '',
  denyApis: '',
  requireApiKey: true,
  allowedApiKeyIds: '',
  allowedSubjects: '',
  dryRunOnly: false,
}

export function McpPublishedEndpointsSection({
  showToast,
}: {
  showToast?: (toast: { type: 'success' | 'error' | 'info'; message: string }) => void
}) {
  const [endpoints, setEndpoints] = useState<PublishedMcpEndpoint[]>([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [draft, setDraft] = useState<DraftState | null>(null)
  const [saving, setSaving] = useState(false)
  const [copiedSlug, setCopiedSlug] = useState<string | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<PublishedMcpEndpoint | null>(null)
  const [deletingSlug, setDeletingSlug] = useState<string | null>(null)

  const loadEndpoints = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      const res = await fetch('/api/mcp-server/endpoints', {
        credentials: 'same-origin',
        cache: 'no-store',
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '加载对外 MCP 端点失败'))
      }
      const data = await res.json().catch(() => ({}))
      setEndpoints(Array.isArray(data?.endpoints) ? data.endpoints : [])
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载对外 MCP 端点失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadEndpoints()
  }, [loadEndpoints])

  const openEdit = (ep: PublishedMcpEndpoint) => {
    setError('')
    setDraft({
      isNew: false,
      slug: ep.slug,
      name: ep.name,
      description: ep.description || '',
      enabled: Boolean(ep.enabled),
      mode: ep.policy?.mode || 'readonly',
      allowedServices: (ep.policy?.allowed_services || []).join(', '),
      allowApis: (ep.policy?.allow_apis || []).join('\n'),
      denyApis: (ep.policy?.deny_apis || []).join('\n'),
      requireApiKey: Boolean(ep.require_api_key),
      allowedApiKeyIds: (ep.allowed_api_key_ids || []).join(', '),
      allowedSubjects: (ep.allowed_subjects || []).join(', '),
      dryRunOnly: Boolean(ep.policy?.dry_run_only),
    })
  }

  const handleSave = async () => {
    if (!draft) return
    setError('')
    const validated = validatePublishedEndpointDraft(draft)
    if (validated.ok === false) {
      setError(validated.error)
      return
    }
    setSaving(true)
    try {
      const targetUrl = draft.isNew
        ? '/api/mcp-server/endpoints'
        : `/api/mcp-server/endpoints/${encodeURIComponent(validated.payload.slug)}`
      const res = await fetch(targetUrl, {
        method: draft.isNew ? 'POST' : 'PUT',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(validated.payload),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '保存 MCP 端点失败'))
      }
      showToast?.({
        type: 'success',
        message: draft.isNew
          ? `已发布端点 /mcp/${validated.payload.slug}`
          : `已更新端点 /mcp/${validated.payload.slug}`,
      })
      setDraft(null)
      await loadEndpoints()
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存 MCP 端点失败')
    } finally {
      setSaving(false)
    }
  }

  const handleDelete = async () => {
    if (!deleteTarget) return
    const target = deleteTarget
    setDeletingSlug(target.slug)
    setError('')
    try {
      const res = await fetch(`/api/mcp-server/endpoints/${encodeURIComponent(target.slug)}`, {
        method: 'DELETE',
        credentials: 'same-origin',
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '删除 MCP 端点失败'))
      }
      setDeleteTarget(null)
      showToast?.({ type: 'success', message: `已删除端点 /mcp/${target.slug}` })
      await loadEndpoints()
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除 MCP 端点失败')
    } finally {
      setDeletingSlug(null)
    }
  }

  const handleCopyConfig = async (ep: PublishedMcpEndpoint) => {
    const httpCfg = ep.client_configs?.streamable_http
    if (!httpCfg || Object.keys(httpCfg).length === 0) {
      showToast?.({ type: 'info', message: '仅管理员可复制完整客户端接入配置' })
      return
    }
    const ok = await copyText(JSON.stringify(httpCfg, null, 2))
    if (ok) {
      setCopiedSlug(ep.slug)
      setTimeout(() => setCopiedSlug((cur) => (cur === ep.slug ? null : cur)), 1800)
      showToast?.({ type: 'success', message: `已复制 /mcp/${ep.slug} 接入 JSON` })
    }
  }

  return (
    <Card className="dark:bg-slate-900 border-slate-200 dark:border-slate-800 shadow-2xs">
      <CardHeader className="py-3.5 px-5 flex flex-row flex-wrap items-center justify-between gap-3">
        <div>
          <CardTitle className="flex items-center gap-2 text-sm font-bold">
            <Route className="h-4 w-4 text-indigo-600 dark:text-indigo-400" />
            <span>多端点发布 (/mcp/&#123;slug&#125;)</span>
          </CardTitle>
          <CardDescription className="text-xs mt-0.5">
            面向不同团队或下游客户端发布独立路径的 MCP 端点，单独配置访问策略、允许的 API Key 与账号白名单。
          </CardDescription>
        </div>
        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={loading}
            onClick={() => void loadEndpoints()}
            className="h-8 text-xs cursor-pointer"
          >
            <RefreshCw className={`mr-1.5 h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            刷新
          </Button>
          <Button
            type="button"
            size="sm"
            onClick={() => {
              setError('')
              setDraft({ ...EMPTY_DRAFT })
            }}
            className="h-8 text-xs gap-1 cursor-pointer"
          >
            <Plus className="h-3.5 w-3.5" />
            <span>新建端点</span>
          </Button>
        </div>
      </CardHeader>

      <CardContent className="px-5 pb-5 pt-0 space-y-3">
        {error && (
          <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700 dark:border-rose-900/60 dark:bg-rose-950/50 dark:text-rose-300">
            {error}
          </div>
        )}

        {draft && (
          <div className="rounded-xl border border-indigo-200 bg-indigo-50/40 p-4 space-y-3 dark:border-indigo-900/60 dark:bg-indigo-950/20">
            <div className="flex items-center justify-between">
              <div className="text-xs font-semibold text-slate-900 dark:text-slate-100">
                {draft.isNew ? '发布新的 MCP 端点' : `编辑端点 /mcp/${draft.slug}`}
              </div>
              <button
                type="button"
                onClick={() => setDraft(null)}
                className="rounded p-1 text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 cursor-pointer"
                aria-label="关闭表单"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
              <label className="text-xs">
                <span className="mb-1 block font-medium text-slate-700 dark:text-slate-300">端点路径标识 (slug)</span>
                <input
                  type="text"
                  disabled={!draft.isNew}
                  placeholder="如 ops-readonly"
                  value={draft.slug}
                  onChange={(e) => setDraft((d) => (d ? { ...d, slug: e.target.value } : d))}
                  className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 font-mono text-xs disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950"
                />
              </label>
              <label className="text-xs">
                <span className="mb-1 block font-medium text-slate-700 dark:text-slate-300">端点名称</span>
                <input
                  type="text"
                  placeholder="如 运维只读团队"
                  value={draft.name}
                  onChange={(e) => setDraft((d) => (d ? { ...d, name: e.target.value } : d))}
                  className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-950"
                />
              </label>
              <label className="text-xs">
                <span className="mb-1 block font-medium text-slate-700 dark:text-slate-300">访问模式</span>
                <select
                  value={draft.mode}
                  onChange={(e) =>
                    setDraft((d) =>
                      d ? { ...d, mode: e.target.value as 'readonly' | 'standard' | 'full' } : d,
                    )
                  }
                  className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-950"
                >
                  <option value="readonly">只读模式 (readonly)</option>
                  <option value="standard">标准写模式 (standard)</option>
                  <option value="full">完全模式 (full)</option>
                </select>
              </label>
              <label className="text-xs sm:col-span-2 lg:col-span-3">
                <span className="mb-1 block font-medium text-slate-700 dark:text-slate-300">用途说明</span>
                <input
                  type="text"
                  placeholder="可选说明"
                  value={draft.description}
                  onChange={(e) => setDraft((d) => (d ? { ...d, description: e.target.value } : d))}
                  className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-950"
                />
              </label>
              <label className="text-xs">
                <span className="mb-1 block font-medium text-slate-700 dark:text-slate-300">允许的服务（逗号分隔）</span>
                <input
                  type="text"
                  placeholder="如 im, live（留空不限）"
                  value={draft.allowedServices}
                  onChange={(e) => setDraft((d) => (d ? { ...d, allowedServices: e.target.value } : d))}
                  className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 font-mono text-xs dark:border-slate-700 dark:bg-slate-950"
                />
              </label>
              <label className="text-xs">
                <span className="mb-1 block font-medium text-slate-700 dark:text-slate-300">允许的 API Key IDs</span>
                <input
                  type="text"
                  placeholder="ak_xxx, ak_yyy（留空不限）"
                  value={draft.allowedApiKeyIds}
                  onChange={(e) => setDraft((d) => (d ? { ...d, allowedApiKeyIds: e.target.value } : d))}
                  className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 font-mono text-xs dark:border-slate-700 dark:bg-slate-950"
                />
              </label>
              <label className="text-xs">
                <span className="mb-1 block font-medium text-slate-700 dark:text-slate-300">允许的账号 subject</span>
                <input
                  type="text"
                  placeholder="alice, bob（留空不限）"
                  value={draft.allowedSubjects}
                  onChange={(e) => setDraft((d) => (d ? { ...d, allowedSubjects: e.target.value } : d))}
                  className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 font-mono text-xs dark:border-slate-700 dark:bg-slate-950"
                />
              </label>
              <label className="text-xs">
                <span className="mb-1 block font-medium text-slate-700 dark:text-slate-300">白名单规则（每行一条）</span>
                <textarea
                  rows={2}
                  placeholder="如 im:query_*"
                  value={draft.allowApis}
                  onChange={(e) => setDraft((d) => (d ? { ...d, allowApis: e.target.value } : d))}
                  className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 font-mono text-xs dark:border-slate-700 dark:bg-slate-950"
                />
              </label>
              <label className="text-xs">
                <span className="mb-1 block font-medium text-slate-700 dark:text-slate-300">黑名单规则（每行一条）</span>
                <textarea
                  rows={2}
                  placeholder="如 *:delete_*"
                  value={draft.denyApis}
                  onChange={(e) => setDraft((d) => (d ? { ...d, denyApis: e.target.value } : d))}
                  className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 font-mono text-xs dark:border-slate-700 dark:bg-slate-950"
                />
              </label>
              <div className="flex flex-col justify-center gap-2 text-xs">
                <label className="inline-flex items-center gap-2 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={draft.enabled}
                    onChange={(e) => setDraft((d) => (d ? { ...d, enabled: e.target.checked } : d))}
                    className="h-3.5 w-3.5 accent-indigo-600"
                  />
                  <span>启用该端点</span>
                </label>
                <label className="inline-flex items-center gap-2 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={draft.requireApiKey}
                    onChange={(e) => setDraft((d) => (d ? { ...d, requireApiKey: e.target.checked } : d))}
                    className="h-3.5 w-3.5 accent-indigo-600"
                  />
                  <span>强制仅允许 API Key 访问</span>
                </label>
                <label className="inline-flex items-center gap-2 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={draft.dryRunOnly}
                    onChange={(e) => setDraft((d) => (d ? { ...d, dryRunOnly: e.target.checked } : d))}
                    className="h-3.5 w-3.5 accent-amber-600"
                  />
                  <span>仅允许 Dry-Run 演练</span>
                </label>
              </div>
            </div>
            <div className="flex items-center justify-end gap-2">
              <Button type="button" variant="outline" size="sm" onClick={() => setDraft(null)} className="h-8 text-xs cursor-pointer">
                取消
              </Button>
              <Button type="button" size="sm" disabled={saving} onClick={() => void handleSave()} className="h-8 text-xs cursor-pointer">
                {saving && <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />}
                保存端点
              </Button>
            </div>
          </div>
        )}

        {endpoints.length === 0 ? (
          <div className="rounded-lg border border-dashed border-slate-200 py-6 text-center text-xs text-slate-400 dark:border-slate-800">
            暂无独立发布的 MCP 端点。当前默认仅对外暴露 /mcp。
          </div>
        ) : (
          <div className="space-y-2">
            {endpoints.map((ep) => (
              <div
                key={ep.slug}
                className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-slate-200 bg-slate-50/50 px-3.5 py-2.5 dark:border-slate-800 dark:bg-slate-950/50"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono text-xs font-semibold text-indigo-700 dark:text-indigo-300">
                      /mcp/{ep.slug}
                    </span>
                    <span className="text-xs font-medium text-slate-800 dark:text-slate-100">
                      {ep.name}
                    </span>
                    <Badge variant={ep.enabled ? 'default' : 'secondary'} className="text-[10px]">
                      {ep.enabled ? '启用' : '停用'}
                    </Badge>
                    <Badge variant="outline" className="text-[10px] font-mono">
                      {ep.policy?.mode || 'readonly'}
                    </Badge>
                    {ep.require_api_key && (
                      <Badge variant="outline" className="text-[10px] border-amber-300 text-amber-700 dark:border-amber-800 dark:text-amber-300">
                        仅 API Key
                      </Badge>
                    )}
                    {ep.coverage && (
                      <span className="text-[10px] font-mono text-slate-500 dark:text-slate-400">
                        开放 {ep.coverage.allowed_apis}/{ep.coverage.total_apis} 接口
                      </span>
                    )}
                  </div>
                  {(ep.description || ep.allowed_api_key_ids.length > 0 || ep.allowed_subjects.length > 0) && (
                    <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                      {ep.description && <span>{ep.description}</span>}
                      {ep.allowed_api_key_ids.length > 0 && (
                        <span>Key 限定：{ep.allowed_api_key_ids.length} 个</span>
                      )}
                      {ep.allowed_subjects.length > 0 && (
                        <span>账号限定：{ep.allowed_subjects.length} 个</span>
                      )}
                    </div>
                  )}
                </div>
                <div className="flex items-center gap-1.5">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={() => void handleCopyConfig(ep)}
                    className="h-7 px-2 text-[11px] gap-1 cursor-pointer"
                  >
                    {copiedSlug === ep.slug ? <Check className="h-3 w-3 text-emerald-500" /> : <Copy className="h-3 w-3" />}
                    <span>{copiedSlug === ep.slug ? '已复制' : '复制配置'}</span>
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    onClick={() => openEdit(ep)}
                    className="h-7 px-2 text-[11px] cursor-pointer"
                    aria-label={`编辑 ${ep.slug}`}
                  >
                    <Edit3 className="h-3.5 w-3.5" />
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    disabled={deletingSlug === ep.slug}
                    onClick={() => setDeleteTarget(ep)}
                    className="h-7 px-2 text-[11px] text-rose-600 hover:text-rose-700 cursor-pointer"
                    aria-label={`删除 ${ep.slug}`}
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </Button>
                </div>
              </div>
            ))}
          </div>
        )}
      </CardContent>

      {deleteTarget && (
        <ConfirmationDialog
          title={`删除 MCP 端点 /mcp/${deleteTarget.slug}？`}
          description="删除后使用该路径的外部客户端将立即收到 404，不影响默认 /mcp 端点或其他已发布端点。"
          confirmLabel="确认删除"
          destructive
          onCancel={() => setDeleteTarget(null)}
          onConfirm={() => void handleDelete()}
        />
      )}
    </Card>
  )
}
