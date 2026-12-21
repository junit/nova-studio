import React, { useRef, useState } from 'react'
import { FileText, FileJson, FileUp, Download, ChevronDown, ChevronRight } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { Card, CardHeader, CardTitle, CardDescription, CardContent } from '@/components/ui/card'
import type { UnifiedProviderProfile } from '@/stores/apiStore'
import { ServiceAuthFields } from './ServiceAuthFields'
import {
  DEFAULT_SERVICE_AUTH_DRAFT,
  buildServiceAuthPayload,
  hydrateServiceAuthDraft,
  type ServiceAuthDraft,
} from './authDraft'
import { FORMAT_LABELS, type ImportPreviewResult } from './types'

interface DocImportWizardProps {
  profiles: UnifiedProviderProfile[]
  onCompleted: (serviceId?: string) => Promise<void>
  setFeedback: (fb: { type: 'success' | 'error'; message: string } | null) => void
  showToast: (t: { type: 'success' | 'info' | 'warning' | 'error'; message: string }) => void
}

export const DocImportWizard: React.FC<DocImportWizardProps> = ({
  profiles,
  onCompleted,
  setFeedback,
  showToast,
}) => {
  const [docSourceType, setDocSourceType] = useState<'text' | 'url'>('text')
  const [docUrl, setDocUrl] = useState('')
  const [docContent, setDocContent] = useState('')
  const [uploadedFileName, setUploadedFileName] = useState('')
  const fileInputRef = useRef<HTMLInputElement>(null)
  const [docServiceName, setDocServiceName] = useState('')
  const [docServiceId, setDocServiceId] = useState('')
  const [docBaseUrl, setDocBaseUrl] = useState('')
  const [docBusinessGroup, setDocBusinessGroup] = useState('')
  const [docTagsInput, setDocTagsInput] = useState('')
  const [authDraft, setAuthDraft] = useState<ServiceAuthDraft>({ ...DEFAULT_SERVICE_AUTH_DRAFT })
  const [docDefaultParamsText, setDocDefaultParamsText] = useState('')
  const [showDocAdvanced, setShowDocAdvanced] = useState(false)
  const [importPreview, setImportPreview] = useState<ImportPreviewResult | null>(null)
  const [isPreviewingDoc, setIsPreviewingDoc] = useState(false)
  const [isImportingDoc, setIsImportingDoc] = useState(false)

  const handleFileUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]
    e.target.value = ''
    if (!file) return
    try {
      const text = await file.text()
      setDocSourceType('text')
      setDocContent(text)
      setUploadedFileName(file.name)
      showToast({ type: 'info', message: `已读取文件「${file.name}」，点击「识别并预览接口」解析` })
    } catch (err: any) {
      setFeedback({ type: 'error', message: err?.message || '读取本地文件失败' })
    }
  }

  const handlePreviewDocImport = async () => {
    setIsPreviewingDoc(true)
    setFeedback(null)
    setImportPreview(null)
    try {
      const res = await fetch('/api/protocols/import/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          spec_url: docSourceType === 'url' ? docUrl.trim() : '',
          raw_content: docSourceType === 'text' ? docContent.trim() : '',
          service_id: docServiceId.trim(),
          name: docServiceName.trim(),
          base_url: docBaseUrl.trim(),
        }),
      })
      const json = await res.json().catch(() => ({}))
      if (!res.ok || json.status !== 'success') throw new Error(json.detail || '识别接口文档失败')
      const p: ImportPreviewResult = json.data
      setImportPreview(p)
      if (!docServiceName.trim() && p.suggested_name) setDocServiceName(p.suggested_name)
      if (!docServiceId.trim() && p.suggested_service_id) setDocServiceId(p.suggested_service_id)
      if (!docBaseUrl.trim() && p.base_url) setDocBaseUrl(p.base_url)
      if (p.suggested_auth?.auth_type && authDraft.authScheme === 'none') {
        setAuthDraft(
          hydrateServiceAuthDraft(p.suggested_auth.auth_type, p.suggested_auth.auth_config || {})
        )
      }
    } catch (err: any) {
      setFeedback({ type: 'error', message: err?.message || '识别失败' })
    } finally {
      setIsPreviewingDoc(false)
    }
  }

  const handleCommitDocImport = async (e: React.FormEvent) => {
    e.preventDefault()
    setIsImportingDoc(true)
    setFeedback(null)
    try {
      const builtAuth = buildServiceAuthPayload(authDraft, profiles)
      const parsedDocDefaults = docDefaultParamsText.trim() ? JSON.parse(docDefaultParamsText) : {}
      const res = await fetch('/api/protocols/import/services', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          spec_url: docSourceType === 'url' ? docUrl.trim() : '',
          raw_content: docSourceType === 'text' ? docContent.trim() : '',
          service_id: docServiceId.trim(),
          name: docServiceName.trim(),
          base_url: docBaseUrl.trim(),
          auth_type: builtAuth.authScheme,
          provider_profile_id: builtAuth.providerProfileId,
          default_params: parsedDocDefaults,
          auth_config: builtAuth.authConfig,
          auth_secrets: Object.keys(builtAuth.authSecrets).length > 0 ? builtAuth.authSecrets : undefined,
        }),
      })
      const json = await res.json().catch(() => ({}))
      if (!res.ok || json.status !== 'success') throw new Error(json.detail || '导入服务失败')
      const d = json.data || {}
      const trimmedGroup = docBusinessGroup.trim()
      const parsedTags = docTagsInput
        .split(/[,，]+/)
        .map((s) => s.trim().slice(0, 24))
        .filter(Boolean)
        .slice(0, 10)
      if (d.service_id && (trimmedGroup || parsedTags.length > 0)) {
        try {
          await fetch(`/api/config/services/${encodeURIComponent(d.service_id)}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              ...(trimmedGroup ? { business_group: trimmedGroup } : {}),
              ...(parsedTags.length > 0 ? { tags: parsedTags } : {}),
            }),
          })
        } catch {}
      }
      showToast({
        type: 'success',
        message: `已接入「${d.name || docServiceName}」(${FORMAT_LABELS[json.detected_format] || json.detected_format})`,
      })
      setFeedback({
        type: 'success',
        message: `成功接入「${d.name || docServiceName}」(${d.api_count || 0} 个接口)`,
      })
      setImportPreview(null)
      await onCompleted(d.service_id)
    } catch (err: any) {
      setFeedback({ type: 'error', message: err?.message || '导入服务失败' })
    } finally {
      setIsImportingDoc(false)
    }
  }

  return (
    <Card className="border-slate-200/80 dark:border-slate-800">
      <CardHeader className="pb-3">
        <CardTitle className="text-sm font-bold flex items-center gap-2">
          <FileText className="h-4 w-4 text-purple-600" />
          多格式接口文档自动导入
        </CardTitle>
        <CardDescription className="text-xs">
          直接丢入 OpenAPI 3.0 / Swagger 2.0 / Postman Collection JSON 或一条 `curl` 命令，系统自动识别并转换。
        </CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={handleCommitDocImport} className="space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => setDocSourceType('text')}
              className={`px-3 py-1 rounded-md text-xs font-medium cursor-pointer border ${
                docSourceType === 'text'
                  ? 'bg-purple-600 text-white border-purple-600'
                  : 'bg-white dark:bg-slate-900 border-slate-200 dark:border-slate-700 text-slate-600'
              }`}
            >
              粘贴文档内容 / cURL
            </button>
            <button
              type="button"
              onClick={() => setDocSourceType('url')}
              className={`px-3 py-1 rounded-md text-xs font-medium cursor-pointer border ${
                docSourceType === 'url'
                  ? 'bg-purple-600 text-white border-purple-600'
                  : 'bg-white dark:bg-slate-900 border-slate-200 dark:border-slate-700 text-slate-600'
              }`}
            >
              填写文档 URL
            </button>
            <input
              ref={fileInputRef}
              type="file"
              accept=".json,.yaml,.yml,.txt"
              onChange={(e) => void handleFileUpload(e)}
              className="hidden"
            />
            <button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              className="inline-flex items-center gap-1.5 px-3 py-1 rounded-md text-xs font-medium cursor-pointer border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-700 dark:text-slate-200 hover:border-purple-400"
            >
              <FileUp className="h-3.5 w-3.5 text-purple-600" />
              <span>上传本地 JSON / YAML 文件</span>
            </button>
            {uploadedFileName && (
              <span className="text-[11px] font-mono text-purple-700 dark:text-purple-300 truncate max-w-xs">
                {uploadedFileName}
              </span>
            )}
          </div>

          {docSourceType === 'url' ? (
            <Input
              value={docUrl}
              onChange={(e) => setDocUrl(e.target.value)}
              placeholder="https://api.example.com/swagger.json 或 openapi.yaml"
              className="h-9 text-xs font-mono"
            />
          ) : (
            <textarea
              value={docContent}
              onChange={(e) => setDocContent(e.target.value)}
              rows={5}
              placeholder="直接粘贴 OpenAPI 3.0 / Swagger 2.0 JSON·YAML、Postman 导出 JSON，或者一条 curl -X POST ... 命令"
              className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-950 p-2.5 text-xs font-mono"
            />
          )}

          <div className="flex items-center justify-between gap-2">
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={isPreviewingDoc}
              onClick={() => void handlePreviewDocImport()}
              className="h-8 text-xs gap-1.5 cursor-pointer"
            >
              <FileJson className="h-3.5 w-3.5" />
              <span>{isPreviewingDoc ? '识别中...' : '识别并预览接口'}</span>
            </Button>
            {importPreview && (
              <div className="flex items-center gap-2 text-xs">
                <Badge className="bg-purple-100 text-purple-800 dark:bg-purple-950 dark:text-purple-200">
                  {FORMAT_LABELS[importPreview.detected_format] || importPreview.detected_format}
                </Badge>
                <span className="text-slate-600 dark:text-slate-300 font-medium">
                  识别出 {importPreview.api_count} 个接口
                </span>
              </div>
            )}
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5 pt-1">
            <div>
              <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">
                业务名称
              </label>
              <Input
                value={docServiceName}
                onChange={(e) => setDocServiceName(e.target.value)}
                placeholder="如：订单中心 API"
                className="h-8 text-xs"
              />
            </div>
            <div>
              <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">
                服务地址 (Base URL)
              </label>
              <Input
                value={docBaseUrl}
                onChange={(e) => setDocBaseUrl(e.target.value)}
                placeholder="https://api.example.com"
                className="h-8 text-xs font-mono"
              />
            </div>
          </div>

          <ServiceAuthFields
            draft={authDraft}
            onChange={setAuthDraft}
            profiles={profiles}
            mode="doc"
            endpoint={docBaseUrl}
            hasDetectedSecret={Boolean(importPreview?.suggested_auth?.has_secret)}
            showToast={showToast}
          />

          <button
            type="button"
            onClick={() => setShowDocAdvanced(!showDocAdvanced)}
            className="inline-flex items-center gap-1 text-[11px] text-slate-500 hover:text-slate-800 dark:hover:text-slate-200 cursor-pointer"
          >
            {showDocAdvanced ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            <span>高级设置（业务分组 / 标签 / 环境默认公共参数 JSON）</span>
          </button>
          {showDocAdvanced && (
            <div className="space-y-2.5">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                <Input
                  value={docBusinessGroup}
                  onChange={(e) => setDocBusinessGroup(e.target.value)}
                  placeholder="业务分组（可选），如：交易平台 / 内部工具"
                  className="h-8 text-xs"
                />
                <Input
                  value={docTagsInput}
                  onChange={(e) => setDocTagsInput(e.target.value)}
                  placeholder="标签（可选，逗号分隔），如：prod, crm, v3"
                  className="h-8 text-xs"
                />
              </div>
              <Input
                value={docDefaultParamsText}
                onChange={(e) => setDocDefaultParamsText(e.target.value)}
                placeholder='环境默认公共参数 JSON，如 {"subscriptionId": "...", "api-version": "2024-01-01"}'
                className="h-8 text-xs font-mono"
              />
            </div>
          )}

          <div className="flex justify-end pt-1">
            <Button type="submit" size="sm" disabled={isImportingDoc} className="h-8 text-xs gap-1.5 cursor-pointer">
              <Download className="h-3.5 w-3.5" />
              <span>{isImportingDoc ? '接入中...' : '确认导入并立即使用'}</span>
            </Button>
          </div>
        </form>
      </CardContent>
    </Card>
  )
}
