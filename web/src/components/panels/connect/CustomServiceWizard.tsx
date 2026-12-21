import React, { useEffect, useState } from 'react'
import { Zap, Plus, Trash2, ChevronDown, ChevronRight } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Card, CardHeader, CardTitle, CardDescription, CardContent } from '@/components/ui/card'
import type { UnifiedProviderProfile } from '@/stores/apiStore'
import { EndpointFieldsEditor } from './EndpointFieldsEditor'
import { ServiceAuthFields } from './ServiceAuthFields'
import {
  DEFAULT_SERVICE_AUTH_DRAFT,
  buildServiceAuthPayload,
  hydrateServiceAuthDraft,
  type ServiceAuthDraft,
} from './authDraft'
import {
  formatSummaryFieldsText,
  parseSummaryFieldsText,
  type CustomEndpointDraft,
  type CustomServiceEditPayload,
  type ImportPreviewResult,
  type ServicePresetTemplate,
} from './types'

interface CustomServiceWizardProps {
  profiles: UnifiedProviderProfile[]
  editingData: CustomServiceEditPayload | null
  presetDraft: ServicePresetTemplate | null
  onClearEditing: () => void
  onClearPreset: () => void
  onCompleted: (serviceId?: string) => Promise<void>
  setFeedback: (fb: { type: 'success' | 'error'; message: string } | null) => void
  showToast: (t: { type: 'success' | 'info' | 'warning' | 'error'; message: string }) => void
}

export const CustomServiceWizard: React.FC<CustomServiceWizardProps> = ({
  profiles,
  editingData,
  presetDraft,
  onClearEditing,
  onClearPreset,
  onCompleted,
  setFeedback,
  showToast,
}) => {
  const [editingCustomServiceId, setEditingCustomServiceId] = useState('')
  const [editingEnvMeta, setEditingEnvMeta] = useState({
    env_id: 'default',
    name: '默认环境',
    tag: 'PROD',
  })
  const [customCurlPaste, setCustomCurlPaste] = useState('')
  const [customName, setCustomName] = useState('')
  const [customServiceId, setCustomServiceId] = useState('')
  const [customBaseUrl, setCustomBaseUrl] = useState('')
  const [customDispatchMode, setCustomDispatchMode] = useState<'rest' | 'rpc'>('rest')
  const [customRpcPath, setCustomRpcPath] = useState('/gateway')
  const [customActionIn, setCustomActionIn] = useState<'header' | 'query' | 'body'>('body')
  const [customActionParam, setCustomActionParam] = useState('action')
  const [customWrapperKey, setCustomWrapperKey] = useState('')
  const [customUseJsonRule, setCustomUseJsonRule] = useState(false)
  const [customSuccessField, setCustomSuccessField] = useState('code')
  const [customSuccessValue, setCustomSuccessValue] = useState('0')
  const [customErrMsgField, setCustomErrMsgField] = useState('msg')
  const [authDraft, setAuthDraft] = useState<ServiceAuthDraft>({ ...DEFAULT_SERVICE_AUTH_DRAFT })
  const [customDefaultParamsText, setCustomDefaultParamsText] = useState('')
  const [summaryFieldsText, setSummaryFieldsText] = useState('')
  const [showCustomAdvanced, setShowCustomAdvanced] = useState(false)
  const [customEndpoints, setCustomEndpoints] = useState<CustomEndpointDraft[]>([
    { name: '示例查询', action: 'QueryInfo', http_method: 'POST', path_template: '/query', fields: [] },
  ])
  const [isSavingCustom, setIsSavingCustom] = useState(false)

  useEffect(() => {
    if (!editingData) return
    const rpc = (editingData.rpc_profile || {}) as Record<string, any>
    const actEnv = editingData.active_environment || {}
    setEditingCustomServiceId(editingData.service_id)
    setCustomServiceId(editingData.service_id)
    setEditingEnvMeta({
      env_id: String(actEnv.env_id || 'default'),
      name: String(actEnv.name || '默认环境'),
      tag: String(actEnv.tag || 'PROD'),
    })
    setCustomName(editingData.name || '')
    setCustomBaseUrl(editingData.endpoint || actEnv.endpoint || '')
    setCustomDispatchMode(rpc.dispatch_mode === 'rpc' ? 'rpc' : 'rest')
    setCustomRpcPath(String(rpc.rpc_path || '/gateway'))
    setCustomActionIn((rpc.action_in as 'header' | 'query' | 'body') || 'body')
    setCustomActionParam(String(rpc.action_param || 'action'))
    setCustomWrapperKey(String(rpc.body_envelope?.wrapper_key || ''))
    const rule = rpc.response_rule
    if (rule && rule.mode === 'json_field') {
      setCustomUseJsonRule(true)
      setCustomSuccessField(String(rule.success_field || 'code'))
      setCustomSuccessValue(String((rule.success_values && rule.success_values[0]) ?? '0'))
      setCustomErrMsgField(String(rule.error_message_field || 'msg'))
    } else {
      setCustomUseJsonRule(false)
    }
    setAuthDraft(
      hydrateServiceAuthDraft(
        String(actEnv.auth_scheme || 'none'),
        actEnv.auth_config || {},
        String(actEnv.provider_profile_id || '')
      )
    )
    setCustomDefaultParamsText(
      editingData.default_params && Object.keys(editingData.default_params).length > 0
        ? JSON.stringify(editingData.default_params)
        : ''
    )
    setSummaryFieldsText(formatSummaryFieldsText(editingData.summary_fields))
    const eps = Array.isArray(editingData.catalog) ? editingData.catalog : []
    if (eps.length > 0) {
      setCustomEndpoints(
        eps.map((ep: any) => ({
          operation_id: String(ep.command || ''),
          name: String(ep.name || ep.command || ''),
          action: String(ep.action || ep.command || ''),
          http_method: String(ep.http_method || 'POST'),
          path_template: String(ep.path_template || '/'),
          description: ep.description ? String(ep.description) : undefined,
          category: ep.category ? String(ep.category) : undefined,
          version: ep.version ? String(ep.version) : undefined,
          is_destructive: typeof ep.is_destructive === 'boolean' ? ep.is_destructive : undefined,
          access_level: ep.access_level ? String(ep.access_level) : undefined,
          fields: Array.isArray(ep.fields) ? ep.fields : [],
          sample_payload:
            ep.sample_payload && typeof ep.sample_payload === 'object' ? ep.sample_payload : undefined,
          summary_fields: Array.isArray(ep.summary_fields) ? ep.summary_fields : undefined,
        }))
      )
    }
  }, [editingData])

  useEffect(() => {
    if (!presetDraft) return
    setEditingCustomServiceId('')
    setCustomServiceId(presetDraft.service_id)
    setCustomName(presetDraft.name)
    setCustomBaseUrl(presetDraft.base_url)
    const rpc = presetDraft.rpc_profile || {}
    setCustomDispatchMode(rpc.dispatch_mode === 'rpc' ? 'rpc' : 'rest')
    if (rpc.response_rule?.success_field) {
      setCustomUseJsonRule(true)
      setCustomSuccessField(String(rpc.response_rule.success_field))
      setCustomSuccessValue(String((rpc.response_rule.success_values && rpc.response_rule.success_values[0]) ?? '0'))
      setCustomErrMsgField(String(rpc.response_rule.error_message_field || 'msg'))
    } else {
      setCustomUseJsonRule(false)
    }
    setAuthDraft(hydrateServiceAuthDraft(presetDraft.auth_scheme || 'none', presetDraft.auth_config || {}))
    setCustomDefaultParamsText(
      presetDraft.default_params && Object.keys(presetDraft.default_params).length > 0
        ? JSON.stringify(presetDraft.default_params)
        : ''
    )
    setSummaryFieldsText(formatSummaryFieldsText(presetDraft.summary_fields))
    setCustomEndpoints(
      presetDraft.endpoints.map((ep) => ({
        ...ep,
        operation_id: String(ep.operation_id || ep.action || ''),
        name: String(ep.name || ep.operation_id || ep.action || ''),
        action: String(ep.action || ep.operation_id || ''),
        http_method: String(ep.http_method || 'POST'),
        path_template: String(ep.path_template || '/'),
        fields: [...(ep.fields || [])],
      }))
    )
  }, [presetDraft])

  const handleParseCurlIntoCustom = async () => {
    if (!customCurlPaste.trim()) return
    setFeedback(null)
    try {
      const res = await fetch('/api/protocols/import/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ raw_content: customCurlPaste.trim() }),
      })
      const json = await res.json().catch(() => ({}))
      if (!res.ok || json.status !== 'success') throw new Error(json.detail || 'cURL 解析失败')
      const p: ImportPreviewResult = json.data
      if (p.base_url && !customBaseUrl.trim()) setCustomBaseUrl(p.base_url)
      if (p.suggested_name && !customName.trim()) setCustomName(p.suggested_name)
      if (p.suggested_service_id && !customServiceId.trim()) setCustomServiceId(p.suggested_service_id)
      if (Array.isArray(p.endpoints) && p.endpoints.length > 0) {
        setCustomEndpoints(
          p.endpoints.map((ep) => ({
            name: ep.name || ep.command,
            action: ep.command,
            http_method: ep.http_method || 'POST',
            path_template: ep.path_template || '/',
            fields: [],
          }))
        )
      }
      if (p.suggested_auth?.auth_type && authDraft.authScheme === 'none') {
        setAuthDraft(
          hydrateServiceAuthDraft(p.suggested_auth.auth_type, p.suggested_auth.auth_config || {})
        )
      }
      showToast({ type: 'success', message: '已自动从 cURL 填充服务地址与接口' })
    } catch (err: any) {
      setFeedback({ type: 'error', message: err?.message || 'cURL 解析失败' })
    }
  }

  const handleSaveCustomService = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!customName.trim() || !customBaseUrl.trim()) {
      setFeedback({ type: 'error', message: '请填写业务名称与服务地址 (Base URL)' })
      return
    }
    setIsSavingCustom(true)
    setFeedback(null)
    try {
      const parsedDefaults = customDefaultParamsText.trim() ? JSON.parse(customDefaultParamsText) : {}
      const rpcProfile: Record<string, any> = { dispatch_mode: customDispatchMode }
      if (customDispatchMode === 'rpc') {
        rpcProfile.rpc_path = customRpcPath.trim() || '/'
        rpcProfile.action_in = customActionIn
        rpcProfile.action_param = customActionParam.trim() || 'action'
      }
      if (customWrapperKey.trim()) rpcProfile.body_envelope = { wrapper_key: customWrapperKey.trim() }
      if (customUseJsonRule) {
        const rawS = customSuccessValue.trim()
        const typedS: any =
          rawS === 'true' ? true : rawS === 'false' ? false : /^-?\d+$/.test(rawS) ? Number(rawS) : rawS
        rpcProfile.response_rule = {
          mode: 'json_field',
          success_field: customSuccessField.trim() || 'code',
          success_values: [typedS],
          error_code_field: customSuccessField.trim() || 'code',
          error_message_field: customErrMsgField.trim() || 'msg',
        }
      }
      const builtAuth = buildServiceAuthPayload(authDraft, profiles)
      const summaryFields = parseSummaryFieldsText(summaryFieldsText)
      const res = await fetch('/api/protocols/custom/services', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          service_id: (editingCustomServiceId || customServiceId).trim(),
          name: customName.trim(),
          base_url: customBaseUrl.trim(),
          rpc_profile: rpcProfile,
          summary_fields: summaryFields,
          provider_profile_id: builtAuth.providerProfileId,
          auth_scheme: builtAuth.authScheme,
          auth_config: builtAuth.authConfig,
          auth_secrets: Object.keys(builtAuth.authSecrets).length > 0 ? builtAuth.authSecrets : undefined,
          default_params: parsedDefaults,
          env_id: editingCustomServiceId ? editingEnvMeta.env_id : 'default',
          env_name: editingCustomServiceId ? editingEnvMeta.name : '默认环境',
          env_tag: editingCustomServiceId ? editingEnvMeta.tag : 'PROD',
          endpoints: customEndpoints
            .filter(
              (ep) =>
                String(ep.action || ep.operation_id || '').trim() ||
                String(ep.path_template || '').trim()
            )
            .map((ep) => ({
              ...ep,
              operation_id: String(ep.operation_id || ep.action || '').trim(),
              action: String(ep.action || ep.operation_id || '').trim(),
              name: String(ep.name || ep.action || ep.operation_id || '').trim(),
              path_template: String(ep.path_template || '/').trim() || '/',
              fields: (ep.fields || []).filter((f: any) => String(f?.name || '').trim()),
            })),
        }),
      })
      const json = await res.json().catch(() => ({}))
      if (!res.ok || json.status !== 'success') throw new Error(json.detail || '保存自定义业务失败')
      const d = json.data || {}
      showToast({
        type: 'success',
        message: editingCustomServiceId
          ? `自定义业务「${d.name || customName}」已更新`
          : `自定义业务「${d.name || customName}」已接入`,
      })
      setFeedback({
        type: 'success',
        message: `自定义业务「${d.name || customName}」已就绪，可直接在左上角切换并调试`,
      })
      setEditingCustomServiceId('')
      onClearEditing()
      onClearPreset()
      await onCompleted(d.service_id)
    } catch (err: any) {
      setFeedback({ type: 'error', message: err?.message || '保存自定义业务失败' })
    } finally {
      setIsSavingCustom(false)
    }
  }

  return (
    <Card className="border-slate-200/80 dark:border-slate-800">
      <CardHeader className="pb-3">
        <div className="flex items-center justify-between gap-2">
          <div>
            <CardTitle className="text-sm font-bold flex items-center gap-2">
              <Zap className="h-4 w-4 text-indigo-600" />
              {editingCustomServiceId
                ? `编辑自定义服务 (${editingCustomServiceId})`
                : presetDraft
                ? `基于「${presetDraft.short_name}」模板快速接入`
                : '自定义 / 企业自研业务接入'}
            </CardTitle>
            <CardDescription className="text-xs mt-1">
              支持可视化编辑接口参数、测试登录换票/验签、配置 Agent 高危审批摘要字段与统一 RPC 网关规则。
            </CardDescription>
          </div>
          {(editingCustomServiceId || presetDraft) && (
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={() => {
                setEditingCustomServiceId('')
                setCustomServiceId('')
                setEditingEnvMeta({ env_id: 'default', name: '默认环境', tag: 'PROD' })
                setCustomName('')
                setCustomBaseUrl('')
                setAuthDraft({ ...DEFAULT_SERVICE_AUTH_DRAFT })
                onClearEditing()
                onClearPreset()
              }}
              className="h-7 text-xs cursor-pointer"
            >
              清空 / 退出
            </Button>
          )}
        </div>
      </CardHeader>
      <CardContent>
        <form onSubmit={handleSaveCustomService} className="space-y-4">
          <div className="rounded-xl bg-slate-50 dark:bg-slate-950/60 p-3 border border-slate-200/80 dark:border-slate-800 space-y-2">
            <div className="flex items-center justify-between">
              <span className="text-xs font-semibold text-slate-700 dark:text-slate-200">
                快捷方式：从已有 cURL 命令一键填充（可选）
              </span>
              <Button type="button" size="sm" variant="outline" onClick={() => void handleParseCurlIntoCustom()} className="h-7 text-[11px] cursor-pointer">
                解析填充表单
              </Button>
            </div>
            <textarea value={customCurlPaste} onChange={(e) => setCustomCurlPaste(e.target.value)} rows={2} placeholder="粘贴 curl -X POST https://... 命令，点右上角按钮自动填好地址和接口" className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-2 text-xs font-mono" />
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
            <div>
              <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">业务名称 *</label>
              <Input value={customName} onChange={(e) => setCustomName(e.target.value)} placeholder="如：内部审批网关" className="h-8 text-xs" />
            </div>
            <div>
              <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">服务地址 (Base URL) *</label>
              <Input value={customBaseUrl} onChange={(e) => setCustomBaseUrl(e.target.value)} placeholder="https://gateway.company.internal" className="h-8 text-xs font-mono" />
            </div>
            <div>
              <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">调用风格</label>
              <select value={customDispatchMode} onChange={(e) => setCustomDispatchMode(e.target.value as 'rest' | 'rpc')} className="w-full h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 text-xs">
                <option value="rest">标准 REST (每个接口不同路径)</option>
                <option value="rpc">统一 RPC 网关 (固定路径按 Action 分发)</option>
              </select>
            </div>
          </div>

          {customDispatchMode === 'rpc' && (
            <div className="grid grid-cols-1 sm:grid-cols-4 gap-2.5 rounded-xl bg-indigo-50/50 dark:bg-indigo-950/20 p-3 border border-indigo-200/80 dark:border-indigo-900/50">
              <div>
                <label className="text-[11px] text-slate-600 dark:text-slate-300 block mb-1">网关统一路径</label>
                <Input value={customRpcPath} onChange={(e) => setCustomRpcPath(e.target.value)} placeholder="/gateway" className="h-8 text-xs font-mono" />
              </div>
              <div>
                <label className="text-[11px] text-slate-600 dark:text-slate-300 block mb-1">Action 位置</label>
                <select value={customActionIn} onChange={(e) => setCustomActionIn(e.target.value as 'header' | 'query' | 'body')} className="w-full h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs">
                  <option value="body">JSON Body 字段</option>
                  <option value="header">HTTP Header</option>
                  <option value="query">URL Query 参数</option>
                </select>
              </div>
              <div>
                <label className="text-[11px] text-slate-600 dark:text-slate-300 block mb-1">Action 字段名</label>
                <Input value={customActionParam} onChange={(e) => setCustomActionParam(e.target.value)} placeholder="action / method" className="h-8 text-xs font-mono" />
              </div>
              <div>
                <label className="text-[11px] text-slate-600 dark:text-slate-300 block mb-1">外层包裹 Key (可选)</label>
                <Input value={customWrapperKey} onChange={(e) => setCustomWrapperKey(e.target.value)} placeholder="如 data" className="h-8 text-xs font-mono" />
              </div>
            </div>
          )}

          <ServiceAuthFields
            draft={authDraft}
            onChange={setAuthDraft}
            profiles={profiles}
            mode="custom"
            isEditing={Boolean(editingCustomServiceId)}
            endpoint={customBaseUrl}
            serviceId={editingCustomServiceId}
            envId={editingEnvMeta.env_id}
            showToast={showToast}
          />

          <div className="space-y-2">
            <label className="inline-flex items-center gap-2 text-xs text-slate-700 dark:text-slate-200 cursor-pointer">
              <input type="checkbox" checked={customUseJsonRule} onChange={(e) => setCustomUseJsonRule(e.target.checked)} className="rounded border-slate-300" />
              <span>按返回 JSON 字段判断业务成败（如 code == 0）</span>
            </label>
            {customUseJsonRule && (
              <div className="grid grid-cols-3 gap-2 rounded-xl bg-amber-50/50 dark:bg-amber-950/20 p-3 border border-amber-200/80 dark:border-amber-900/50">
                <div>
                  <label className="text-[11px] text-slate-600 dark:text-slate-300 block mb-1">状态码字段</label>
                  <Input value={customSuccessField} onChange={(e) => setCustomSuccessField(e.target.value)} placeholder="code / errcode" className="h-8 text-xs font-mono" />
                </div>
                <div>
                  <label className="text-[11px] text-slate-600 dark:text-slate-300 block mb-1">代表成功的值</label>
                  <Input value={customSuccessValue} onChange={(e) => setCustomSuccessValue(e.target.value)} placeholder="0 / OK" className="h-8 text-xs font-mono" />
                </div>
                <div>
                  <label className="text-[11px] text-slate-600 dark:text-slate-300 block mb-1">错误消息字段</label>
                  <Input value={customErrMsgField} onChange={(e) => setCustomErrMsgField(e.target.value)} placeholder="msg / errmsg" className="h-8 text-xs font-mono" />
                </div>
              </div>
            )}
          </div>

          <div className="space-y-2.5 border-t border-slate-100 dark:border-slate-800 pt-3">
            <div className="flex items-center justify-between">
              <span className="text-xs font-semibold text-slate-700 dark:text-slate-200">
                接口清单 ({customEndpoints.length})
              </span>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() =>
                  setCustomEndpoints([
                    ...customEndpoints,
                    { name: '', action: '', http_method: 'POST', path_template: '/', fields: [] },
                  ])
                }
                className="h-7 text-[11px] gap-1 cursor-pointer"
              >
                <Plus className="h-3 w-3" />
                <span>加一条接口</span>
              </Button>
            </div>
            {customEndpoints.map((ep, idx) => (
              <div key={idx} className="rounded-xl border border-slate-200/80 dark:border-slate-800 p-2.5 space-y-2 bg-white/70 dark:bg-slate-900/60">
                <div className="grid grid-cols-12 gap-2 items-center">
                  <Input value={ep.name ?? ''} onChange={(e) => { const n = [...customEndpoints]; n[idx] = { ...ep, name: e.target.value }; setCustomEndpoints(n) }} placeholder="接口中文名" className="col-span-3 h-8 text-xs" />
                  <Input value={ep.action ?? ''} onChange={(e) => { const n = [...customEndpoints]; n[idx] = { ...ep, action: e.target.value }; setCustomEndpoints(n) }} placeholder="Action / 操作名" className="col-span-3 h-8 text-xs font-mono" />
                  <select value={ep.http_method || 'POST'} onChange={(e) => { const n = [...customEndpoints]; n[idx] = { ...ep, http_method: e.target.value }; setCustomEndpoints(n) }} className="col-span-2 h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs font-mono">
                    <option value="POST">POST</option>
                    <option value="GET">GET</option>
                    <option value="PUT">PUT</option>
                    <option value="DELETE">DELETE</option>
                  </select>
                  <Input value={ep.path_template ?? ''} onChange={(e) => { const n = [...customEndpoints]; n[idx] = { ...ep, path_template: e.target.value }; setCustomEndpoints(n) }} placeholder={customDispatchMode === 'rpc' ? '固定路径 /gateway' : '/items/{id}'} className="col-span-3 h-8 text-xs font-mono" />
                  <Button type="button" size="sm" variant="ghost" disabled={customEndpoints.length <= 1} onClick={() => setCustomEndpoints(customEndpoints.filter((_, i) => i !== idx))} className="col-span-1 h-8 px-1 text-rose-600 cursor-pointer">
                    <Trash2 className="h-3.5 w-3.5" />
                  </Button>
                </div>
                <label className="inline-flex items-center gap-1.5 text-[11px] text-slate-500 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={Boolean(ep.is_destructive || ep.access_level === 'high_risk')}
                    onChange={(e) => {
                      const n = [...customEndpoints]
                      n[idx] = {
                        ...ep,
                        is_destructive: e.target.checked,
                        access_level: e.target.checked ? 'high_risk' : ep.http_method === 'GET' ? 'read' : 'write',
                      }
                      setCustomEndpoints(n)
                    }}
                    className="rounded border-slate-300"
                  />
                  <span>标记为高危接口（AI Agent 执行前需人工确认）</span>
                </label>
                <EndpointFieldsEditor
                  fields={ep.fields || []}
                  defaultLocation={ep.http_method === 'GET' ? 'query' : 'body'}
                  onChange={(nextFields) => {
                    const n = [...customEndpoints]
                    n[idx] = { ...ep, fields: nextFields }
                    setCustomEndpoints(n)
                  }}
                />
              </div>
            ))}
          </div>

          <button type="button" onClick={() => setShowCustomAdvanced(!showCustomAdvanced)} className="inline-flex items-center gap-1 text-[11px] text-slate-500 hover:text-slate-800 dark:hover:text-slate-200 cursor-pointer">
            {showCustomAdvanced ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            <span>高级设置（服务 ID / 高危审批摘要字段 / 默认公共参数）</span>
          </button>
          {showCustomAdvanced && (
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5 rounded-xl bg-slate-50 dark:bg-slate-950/60 p-3 border border-slate-200/80 dark:border-slate-800">
              <div>
                <label className="text-[11px] text-slate-500 block mb-1">自定义服务 ID</label>
                <Input value={customServiceId} onChange={(e) => setCustomServiceId(e.target.value)} placeholder="留空自动生成" className="h-8 text-xs font-mono" />
              </div>
              <div>
                <label className="text-[11px] text-slate-500 block mb-1">高危审批摘要字段（如 OrderId:订单号, Amount:金额）</label>
                <Input value={summaryFieldsText} onChange={(e) => setSummaryFieldsText(e.target.value)} placeholder="OrderId:订单号, UserId:用户ID" className="h-8 text-xs font-mono" />
              </div>
              <div>
                <label className="text-[11px] text-slate-500 block mb-1">环境默认参数 JSON</label>
                <Input value={customDefaultParamsText} onChange={(e) => setCustomDefaultParamsText(e.target.value)} placeholder='{"api-version": "2023-07-01"}' className="h-8 text-xs font-mono" />
              </div>
            </div>
          )}

          <div className="flex justify-end">
            <Button type="submit" size="sm" disabled={isSavingCustom} className="h-8 text-xs gap-1.5 cursor-pointer">
              <Plus className="h-3.5 w-3.5" />
              <span>{isSavingCustom ? '保存中...' : '保存并立即使用'}</span>
            </Button>
          </div>
        </form>
      </CardContent>
    </Card>
  )
}
