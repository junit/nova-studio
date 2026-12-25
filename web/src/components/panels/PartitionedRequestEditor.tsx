import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertCircle,
  Code,
  FileText,
  FileUp,
  Image as ImageIcon,
  KeyRound,
  Plus,
  RefreshCw,
  RotateCcw,
  ShieldCheck,
  Trash2,
  Upload,
  X,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { JsonCodeEditor } from '@/components/common/JsonCodeEditor'
import { SchemaTreeForm } from '@/components/panels/SchemaTreeForm'
import {
  ParamGridRow,
  ParamGridTable,
  ParamTypePill,
} from '@/components/panels/workbench/ParamGridTable'
import {
  ExpandedJsonParamPanel,
  inferParamFieldKind,
  ParamValueControl,
} from '@/components/panels/workbench/ParamValueEditors'
import { bulkTextToKvRows, kvRowsToBulkText } from '@/lib/bulk-kv'
import type { ApiField, ApiMeta, CloudService } from '@/stores/apiStore'
import {
  buildOpenApiAuthHeaders,
  getActiveOpenApiEnv,
  getApiHttpMethod,
  getOpenApiAuthQueryParam,
  OpenApiAuthMode,
  OpenApiBodyMode,
  OpenApiFormDataRow,
  OpenApiKvRow,
  OpenApiRequestDraft,
  partitionOpenApiFields,
} from '@/lib/workbench-protocol'

const MAX_UPLOAD_BYTES = 10 * 1024 * 1024 // 10 MiB (matches backend DEFAULT_MAX_OPENAPI_UPLOAD_BYTES)

const COMMON_HEADER_SUGGESTIONS = [
  'Accept',
  'Accept-Language',
  'Cache-Control',
  'Content-Type',
  'If-Match',
  'If-None-Match',
  'Origin',
  'Referer',
  'User-Agent',
  'X-Correlation-Id',
  'X-Forwarded-For',
  'X-Request-Id',
  'X-Trace-Id',
]

const RAW_CONTENT_TYPES = [
  { value: 'application/xml', label: 'XML (application/xml)' },
  { value: 'text/plain', label: 'Text (text/plain)' },
  { value: 'text/html', label: 'HTML (text/html)' },
  { value: 'application/json', label: 'JSON (application/json)' },
  { value: 'application/javascript', label: 'JavaScript (application/javascript)' },
]

const BODY_MODE_OPTIONS: Array<{ mode: OpenApiBodyMode; label: string }> = [
  { mode: 'none', label: 'none' },
  { mode: 'json', label: 'json' },
  { mode: 'form-data', label: 'form-data' },
  { mode: 'urlencoded', label: 'x-www-form-urlencoded' },
  { mode: 'binary', label: 'binary' },
  { mode: 'raw', label: 'raw' },
]

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

function readFileAsBase64(file: File): Promise<{
  filename: string
  contentType: string
  dataBase64: string
  fileSize: number
}> {
  return new Promise((resolve, reject) => {
    if (file.size > MAX_UPLOAD_BYTES) {
      reject(new Error(`文件「${file.name}」大小 (${formatBytes(file.size)}) 超过单次上传上限 10 MB`))
      return
    }
    const reader = new FileReader()
    reader.onload = () => {
      const dataUrl = typeof reader.result === 'string' ? reader.result : ''
      const commaIdx = dataUrl.indexOf(',')
      const base64 = commaIdx >= 0 ? dataUrl.slice(commaIdx + 1) : dataUrl
      resolve({
        filename: file.name,
        contentType: file.type || 'application/octet-stream',
        dataBase64: base64,
        fileSize: file.size,
      })
    }
    reader.onerror = () => reject(new Error(`读取文件「${file.name}」失败`))
    reader.readAsDataURL(file)
  })
}

function createCustomRowId(prefix: string): string {
  return `${prefix}_custom_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`
}

export interface PartitionedRequestEditorProps {
  api: ApiMeta
  service: CloudService | null
  activeTab: 'params' | 'body' | 'headers' | 'cookies' | 'auth'
  draft: OpenApiRequestDraft
  onChange: (next: OpenApiRequestDraft) => void
  onReset: () => void
  onSwitchTab: (tab: 'params' | 'body' | 'headers' | 'cookies' | 'auth') => void
}

const TOKEN_AUTH_TYPES = new Set([
  'oauth2_client_credentials',
  'endpoint_login',
  'gcp_service_account',
])

export const PartitionedRequestEditor: React.FC<PartitionedRequestEditorProps> = ({
  api,
  service,
  activeTab,
  draft,
  onChange,
  onReset,
  onSwitchTab,
}) => {
  const [uploadError, setUploadError] = useState<string | null>(null)
  const [isDraggingFile, setIsDraggingFile] = useState(false)
  const [jsonSwitchError, setJsonSwitchError] = useState<string | null>(null)
  const [tokenCacheStatus, setTokenCacheStatus] = useState<{
    loading: boolean
    cached: boolean
    entries: Array<{ token_type: string; expires_at: number; remaining_seconds: number }>
    error?: string
  }>({ loading: false, cached: false, entries: [] })
  const [clearingTokenCache, setClearingTokenCache] = useState(false)
  const [bulkMode, setBulkMode] = useState<Partial<Record<'queryParams' | 'headers' | 'cookies' | 'bodyUrlEncoded', boolean>>>({})
  const [bulkText, setBulkText] = useState<Partial<Record<'queryParams' | 'headers' | 'cookies' | 'bodyUrlEncoded', string>>>({})
  const [expandedParamRows, setExpandedParamRows] = useState<Record<string, boolean>>({})
  const binaryFileInputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    setExpandedParamRows({})
    setBulkMode({})
    setBulkText({})
  }, [api.api_id])

  const toggleBulkMode = (section: 'queryParams' | 'headers' | 'cookies' | 'bodyUrlEncoded', prefix: string) => {
    const nextEnabled = !bulkMode[section]
    if (nextEnabled) {
      setBulkText((prev) => ({ ...prev, [section]: kvRowsToBulkText(draft[section] || []) }))
    } else {
      const parsed = bulkTextToKvRows(bulkText[section] || '', draft[section] || [], prefix)
      updateKvList(section, () => parsed)
    }
    setBulkMode((prev) => ({ ...prev, [section]: nextEnabled }))
  }

  const renderBulkEditor = (section: 'queryParams' | 'headers' | 'cookies' | 'bodyUrlEncoded', prefix: string) => (
    <div className="space-y-1.5">
      <textarea
        rows={6}
        value={bulkText[section] ?? ''}
        onChange={(e) => {
          const val = e.target.value
          setBulkText((prev) => ({ ...prev, [section]: val }))
          updateKvList(section, (rows) => bulkTextToKvRows(val, rows, prefix))
        }}
        placeholder={'每行一条：Key: Value 或 Key=Value\n// 行首加 // 表示暂不启用'}
        className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-3 text-xs font-mono leading-relaxed text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-1 focus:ring-blue-500"
      />
      <p className="text-[11px] text-slate-400 dark:text-slate-500">
        支持直接粘贴 DevTools 或文档里的多行键值对（<code className="font-mono">Key: Value</code> 或 <code className="font-mono">key=value</code>），行首 <code className="font-mono">//</code> 表示保留但暂不发送。
      </p>
    </div>
  )

  const partitions = useMemo(() => partitionOpenApiFields(api, api.fields || []), [api])
  const queryFieldsByName = useMemo(
    () => new Map(partitions.queryFields.map((f) => [f.name, f])),
    [partitions.queryFields]
  )
  const headerFieldsByName = useMemo(
    () => new Map(partitions.headerFields.map((f) => [f.name, f])),
    [partitions.headerFields]
  )
  const cookieFieldsByName = useMemo(
    () => new Map(partitions.cookieFields.map((f) => [f.name, f])),
    [partitions.cookieFields]
  )
  const httpMethod = getApiHttpMethod(api)
  const activeEnv = useMemo(() => getActiveOpenApiEnv(service), [service])

  const effectiveAutoHeaders = useMemo(() => {
    const baseHeaders = buildOpenApiAuthHeaders(service, false)
    const filtered = baseHeaders.filter((h) => h.key.toLowerCase() !== 'content-type')
    const out = []

    const allowBody = !['GET', 'HEAD', 'OPTIONS'].includes(httpMethod)
    if (allowBody && draft.bodyMode !== 'none') {
      const ctVal =
        draft.bodyMode === 'form-data'
          ? 'multipart/form-data; boundary=<auto>'
          : draft.bodyMode === 'urlencoded'
          ? 'application/x-www-form-urlencoded; charset=utf-8'
          : draft.bodyMode === 'binary'
          ? draft.contentType || draft.bodyBinary?.contentType || 'application/octet-stream'
          : draft.bodyMode === 'raw'
          ? draft.contentType || 'text/plain; charset=utf-8'
          : draft.contentType || 'application/json; charset=utf-8'
      out.push({
        key: 'Content-Type',
        value: ctVal,
        desc: `由 Body 模式 (${draft.bodyMode}) 自动设置，也可在下方自定义请求头中覆盖`,
        required: true,
      })
    }

    // Reflect per-request Auth override cleanly in auto headers
    if (draft.auth.mode === 'inherit') {
      out.push(...filtered)
    } else {
      const acceptRow = filtered.find((h) => h.key.toLowerCase() === 'accept')
      if (acceptRow) out.push(acceptRow)
      if (draft.auth.mode === 'bearer') {
        out.push({
          key: 'Authorization',
          value: draft.auth.token ? 'Bearer <临时覆盖 Token>' : 'Bearer <未填写 Token>',
          desc: '本次调试临时覆盖鉴权（Auth 标签页）',
          required: true,
        })
      } else if (draft.auth.mode === 'basic') {
        out.push({
          key: 'Authorization',
          value: draft.auth.username ? `Basic <${draft.auth.username}:***>` : 'Basic <未填写凭据>',
          desc: '本次调试临时覆盖 Basic Auth（Auth 标签页）',
          required: true,
        })
      } else if (draft.auth.mode === 'api_key' && draft.auth.apiKeyIn !== 'query') {
        out.push({
          key: (draft.auth.apiKeyName || 'X-API-Key').trim() || 'X-API-Key',
          value: draft.auth.apiKeyValue ? '<临时覆盖 API Key>' : '<未填写 API Key>',
          desc: '本次调试临时覆盖 API Key Header（Auth 标签页）',
          required: true,
        })
      } else if (draft.auth.mode === 'headers') {
        const hdrs = (draft.auth.headers || []).filter((h) => h.enabled && h.key.trim())
        if (hdrs.length > 0) {
          for (const h of hdrs) {
            out.push({
              key: h.key.trim(),
              value: h.value ? '<临时覆盖认证头>' : '<空>',
              desc: '本次调试临时覆盖自定义认证头（Auth 标签页）',
              required: true,
            })
          }
        } else {
          out.push({
            key: 'Custom Auth Headers',
            value: '<未添加自定义认证头>',
            desc: '请在 Auth 标签页添加认证请求头',
            required: false,
          })
        }
      }
    }
    return out
  }, [service, httpMethod, draft.bodyMode, draft.contentType, draft.bodyBinary, draft.auth])

  const envAuthType = (activeEnv?.auth_type || 'none').toLowerCase()
  const supportsTokenCache = Boolean(
    service?.id && activeEnv?.id && TOKEN_AUTH_TYPES.has(envAuthType)
  )

  const refreshTokenCache = useCallback(async () => {
    if (!supportsTokenCache || !service?.id || !activeEnv?.id) return
    setTokenCacheStatus((prev) => ({ ...prev, loading: true, error: undefined }))
    try {
      const res = await fetch(
        `/api/config/services/${encodeURIComponent(service.id)}/envs/${encodeURIComponent(activeEnv.id)}/token-cache`
      )
      if (!res.ok) {
        setTokenCacheStatus({ loading: false, cached: false, entries: [], error: `状态获取失败 (${res.status})` })
        return
      }
      const data = await res.json()
      setTokenCacheStatus({
        loading: false,
        cached: Boolean(data?.cached),
        entries: Array.isArray(data?.entries) ? data.entries : [],
      })
    } catch {
      setTokenCacheStatus({ loading: false, cached: false, entries: [], error: '无法连接服务端检查缓存' })
    }
  }, [supportsTokenCache, service?.id, activeEnv?.id])

  const handleClearTokenCache = async () => {
    if (!supportsTokenCache || !service?.id || !activeEnv?.id) return
    setClearingTokenCache(true)
    try {
      const res = await fetch(
        `/api/config/services/${encodeURIComponent(service.id)}/envs/${encodeURIComponent(activeEnv.id)}/token-cache/clear`,
        { method: 'POST' }
      )
      if (res.ok) {
        setTokenCacheStatus({ loading: false, cached: false, entries: [] })
      } else {
        setTokenCacheStatus((prev) => ({ ...prev, error: `清除失败 (${res.status})` }))
      }
    } catch {
      setTokenCacheStatus((prev) => ({ ...prev, error: '网络错误，清除缓存失败' }))
    } finally {
      setClearingTokenCache(false)
    }
  }

  useEffect(() => {
    if (activeTab === 'auth' && draft.auth.mode === 'inherit' && supportsTokenCache) {
      void refreshTokenCache()
    }
  }, [activeTab, draft.auth.mode, supportsTokenCache, refreshTokenCache])

  const effectiveAuthQueryParam = useMemo(() => {
    if (draft.auth.mode === 'api_key' && draft.auth.apiKeyIn === 'query') {
      return {
        key: (draft.auth.apiKeyName || 'api_key').trim() || 'api_key',
        value: draft.auth.apiKeyValue ? '<临时覆盖 API Key>' : '<未填写 API Key>',
        desc: '本次调试临时覆盖的 Query API Key（在 Auth 标签页修改）',
      }
    }
    if (draft.auth.mode === 'inherit') {
      return getOpenApiAuthQueryParam(service)
    }
    return null
  }, [draft.auth, service])

  // Helpers for KV rows
  const updateKvList = (
    field: 'queryParams' | 'headers' | 'cookies' | 'bodyUrlEncoded',
    updater: (rows: OpenApiKvRow[]) => OpenApiKvRow[]
  ) => {
    onChange({
      ...draft,
      [field]: updater(draft[field] || []),
    })
  }

  const updateFormDataList = (updater: (rows: OpenApiFormDataRow[]) => OpenApiFormDataRow[]) => {
    onChange({
      ...draft,
      bodyFormData: updater(draft.bodyFormData || []),
    })
  }

  const handleSelectBodyMode = (nextMode: OpenApiBodyMode) => {
    let nextCt = draft.contentType
    if (nextMode === 'json' && (!nextCt || !nextCt.includes('json'))) {
      nextCt = 'application/json'
    } else if (nextMode === 'urlencoded') {
      nextCt = 'application/x-www-form-urlencoded'
    } else if (nextMode === 'form-data') {
      nextCt = 'multipart/form-data'
    } else if (nextMode === 'binary' && (!nextCt || nextCt.includes('json') || nextCt.includes('form'))) {
      nextCt = draft.bodyBinary?.contentType || 'application/octet-stream'
    } else if (nextMode === 'raw' && (!nextCt || nextCt.includes('form') || nextCt.includes('octet-stream'))) {
      const xmlMedia = (api.request_media_types || []).find((m) => m.body_mode === 'raw')
      nextCt = xmlMedia?.media_type || 'text/plain'
    } else if (nextMode === 'none') {
      nextCt = ''
    }
    onChange({
      ...draft,
      bodyMode: nextMode,
      contentType: nextCt,
    })
  }

  const handleApplyMediaTypeSpec = (spec: {
    media_type: string
    body_mode: string
    sample?: any
  }) => {
    const mode = (spec.body_mode || 'raw') as OpenApiBodyMode
    const prevSpec = (api.request_media_types || []).find((m) => m.media_type === draft.contentType)
    const patch: Partial<OpenApiRequestDraft> = {
      bodyMode: mode,
      contentType: spec.media_type,
    }
    if (mode === 'json' && spec.sample !== undefined) {
      const curTrim = draft.bodyJsonText.trim()
      const prevSampleText =
        prevSpec?.sample !== undefined ? JSON.stringify(prevSpec.sample, null, 2).trim() : ''
      if (!curTrim || curTrim === '{}' || (prevSampleText && curTrim === prevSampleText)) {
        patch.bodyJsonText = JSON.stringify(spec.sample, null, 2)
        patch.bodyJsonError = null
      }
    }
    if (mode === 'raw' && typeof spec.sample === 'string') {
      const curRaw = draft.bodyRawText.trim()
      const prevRawSample = typeof prevSpec?.sample === 'string' ? prevSpec.sample.trim() : ''
      if (!curRaw || (prevRawSample && curRaw === prevRawSample)) {
        patch.bodyRawText = spec.sample
      }
    }
    setJsonSwitchError(null)
    onChange({ ...draft, ...patch })
  }

  const handleBinaryFilePicked = async (file: File | undefined) => {
    if (!file) return
    setUploadError(null)
    try {
      const encoded = await readFileAsBase64(file)
      onChange({
        ...draft,
        bodyMode: 'binary',
        contentType:
          draft.contentType && draft.contentType !== 'application/json'
            ? draft.contentType
            : encoded.contentType || 'application/octet-stream',
        bodyBinary: encoded,
      })
    } catch (err: any) {
      setUploadError(err?.message || '读取文件失败')
    }
  }

  const handleFormDataFilePicked = async (rowId: string, file: File | undefined) => {
    if (!file) return
    setUploadError(null)
    try {
      const encoded = await readFileAsBase64(file)
      updateFormDataList((rows) =>
        rows.map((r) =>
          r.id === rowId
            ? {
                ...r,
                enabled: true,
                type: 'file',
                filename: encoded.filename,
                contentType: encoded.contentType,
                dataBase64: encoded.dataBase64,
                fileSize: encoded.fileSize,
              }
            : r
        )
      )
    } catch (err: any) {
      setUploadError(err?.message || '读取文件失败')
    }
  }

  // Parse JSON body for unified SchemaTreeForm (supports BOTH objects and top-level arrays)
  const parsedJsonState = useMemo<{ value: any; valid: boolean; error: string | null }>(() => {
    if (draft.bodyMode !== 'json') return { value: {}, valid: true, error: null }
    const raw = (draft.bodyJsonText || '').trim()
    if (!raw) {
      return {
        value: api.request_body_schema_type === 'array' ? [] : {},
        valid: true,
        error: null,
      }
    }
    try {
      const parsed = JSON.parse(raw)
      return { value: parsed, valid: true, error: null }
    } catch (e: any) {
      return { value: null, valid: false, error: e?.message || 'JSON 语法错误' }
    }
  }, [draft.bodyMode, draft.bodyJsonText, api.request_body_schema_type])

  const activeJsonMediaSpec = useMemo(() => {
    const list = api.request_media_types || []
    return list.find((m) => m.media_type === draft.contentType) || list.find((m) => m.body_mode === 'json') || null
  }, [api.request_media_types, draft.contentType])

  const isJsonContainer =
    parsedJsonState.valid &&
    parsedJsonState.value !== null &&
    typeof parsedJsonState.value === 'object'

  const toggleExpandedParamRow = (rowId: string) => {
    setExpandedParamRows((prev) => ({ ...prev, [rowId]: !prev[rowId] }))
  }

  const renderKvValueControl = (
    row: OpenApiKvRow,
    onUpdateValue: (val: string) => void,
    placeholder?: string,
    field?: ApiField
  ) => (
    <ParamValueControl
      row={row}
      field={field}
      placeholder={placeholder}
      isJsonExpanded={Boolean(expandedParamRows[row.id])}
      onToggleJsonExpand={() => toggleExpandedParamRow(row.id)}
      onChange={onUpdateValue}
    />
  )

  const renderPathFieldInput = (field: ApiField) => {
    const val = draft.pathParams[field.name] ?? ''
    if (Array.isArray(field.enum) && field.enum.length > 0) {
      const stringOpts = field.enum.map((v) => String(v))
      return (
        <select
          value={val}
          onChange={(e) =>
            onChange({
              ...draft,
              pathParams: { ...draft.pathParams, [field.name]: e.target.value },
            })
          }
          className="w-full h-7 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs font-mono"
        >
          <option value="">-- 请选择 --</option>
          {stringOpts.map((opt) => (
            <option key={opt} value={opt}>
              {opt}
            </option>
          ))}
        </select>
      )
    }
    const lowerType = (field.type || '').toLowerCase()
    if (lowerType === 'boolean' || lowerType === 'bool') {
      return (
        <select
          value={val}
          onChange={(e) =>
            onChange({
              ...draft,
              pathParams: { ...draft.pathParams, [field.name]: e.target.value },
            })
          }
          className="w-full h-7 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs font-mono"
        >
          <option value="">-- 请选择 --</option>
          <option value="true">true</option>
          <option value="false">false</option>
        </select>
      )
    }
    return (
      <Input
        value={val}
        onChange={(e) =>
          onChange({
            ...draft,
            pathParams: { ...draft.pathParams, [field.name]: e.target.value },
          })
        }
        placeholder={field.placeholder || `必填路径参数 {${field.name}}`}
        className={`h-7 text-xs font-mono bg-white dark:bg-slate-900 ${
          !val.trim()
            ? 'border-amber-300 dark:border-amber-700 focus-visible:ring-amber-500'
            : 'border-slate-200 dark:border-slate-700'
        }`}
      />
    )
  }

  if (activeTab === 'params') {
    return (
      <div className="space-y-4">
        {/* Path Params */}
        {partitions.pathFields.length > 0 && (
          <div className="space-y-2">
            <div className="flex items-center justify-between text-xs">
              <span className="font-semibold text-slate-700 dark:text-slate-300">
                Path 路径参数
              </span>
              <span className="font-mono text-[11px] text-slate-400 dark:text-slate-500">
                自动替换 URL 模板中的 {'{param}'}
              </span>
            </div>
            <ParamGridTable>
              {partitions.pathFields.map((field) => {
                const desc =
                  field.help_text || (field.label !== field.name ? field.label : '') || '—'
                return (
                  <ParamGridRow
                    key={field.name}
                    enabledSlot={
                      <input
                        type="checkbox"
                        checked
                        readOnly
                        disabled
                        title="Path 路径参数必填"
                        className="rounded border-slate-300 opacity-60 cursor-not-allowed"
                      />
                    }
                    nameSlot={
                      <span
                        className="font-mono font-semibold text-slate-800 dark:text-slate-200 truncate"
                        title={`{${field.name}}`}
                      >
                        {'{' + field.name + '}'}
                        <span className="text-rose-500 ml-0.5 font-bold">*</span>
                      </span>
                    }
                    typeSlot={<ParamTypePill type={field.type} format={field.format} />}
                    valueSlot={renderPathFieldInput(field)}
                    descSlot={
                      <span className="truncate" title={desc}>
                        {desc}
                      </span>
                    }
                    actionSlot={
                      <span className="text-[10px] text-slate-400 dark:text-slate-500 select-none">
                        必填
                      </span>
                    }
                  />
                )
              })}
            </ParamGridTable>
          </div>
        )}

        {/* Query Params (Postman style, supports add/remove/enable toggle on EVERY HTTP method) */}
        <div className="space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
            <div className="flex items-center gap-2">
              <span className="font-semibold text-slate-700 dark:text-slate-300">
                Query 查询参数
              </span>
              <span className="text-[11px] text-slate-400 dark:text-slate-500">
                勾选控制是否发送，实时同步地址栏与 cURL
              </span>
            </div>
            <div className="flex items-center gap-1.5">
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => toggleBulkMode('queryParams', 'q')}
                className="h-7 px-2 text-[11px] cursor-pointer text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200"
              >
                {bulkMode.queryParams ? '表格模式' : '批量编辑'}
              </Button>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={Boolean(bulkMode.queryParams)}
                onClick={() =>
                  updateKvList('queryParams', (rows) => [
                    ...rows,
                    { id: createCustomRowId('q'), enabled: true, key: '', value: '' },
                  ])
                }
                className="h-7 px-2.5 text-[11px] gap-1 cursor-pointer"
              >
                <Plus className="h-3 w-3" />
                添加 Query 参数
              </Button>
            </div>
          </div>

          {bulkMode.queryParams ? (
            renderBulkEditor('queryParams', 'q')
          ) : draft.queryParams.length > 0 || effectiveAuthQueryParam ? (
            <ParamGridTable>
              {effectiveAuthQueryParam && (
                <ParamGridRow
                  highlighted
                  enabledSlot={
                    <input
                      type="checkbox"
                      checked
                      readOnly
                      disabled
                      className="rounded opacity-60 cursor-not-allowed"
                    />
                  }
                  nameSlot={
                    <div className="font-mono font-semibold text-slate-800 dark:text-slate-200 flex items-center gap-1 min-w-0">
                      <span className="truncate">{effectiveAuthQueryParam.key}</span>
                      <span className="text-[9px] px-1 py-0.2 rounded bg-blue-50 dark:bg-blue-950 text-blue-600 dark:text-blue-400 border border-blue-200 dark:border-blue-800 shrink-0">
                        鉴权
                      </span>
                    </div>
                  }
                  typeSlot={<ParamTypePill type="string" />}
                  valueSlot={
                    <span className="block font-mono text-blue-600 dark:text-blue-400 truncate px-1">
                      {effectiveAuthQueryParam.value}
                    </span>
                  }
                  descSlot={
                    <span className="truncate" title={effectiveAuthQueryParam.desc}>
                      {effectiveAuthQueryParam.desc}
                    </span>
                  }
                  actionSlot={
                    <span className="text-[10px] text-slate-400 dark:text-slate-500 select-none">
                      自动
                    </span>
                  }
                />
              )}
              {draft.queryParams.map((row) => {
                const desc = row.description || (row.declared ? '—' : '自定义参数')
                const matchedField = queryFieldsByName.get(row.key)
                const kind = inferParamFieldKind(row, matchedField)
                const isJsonParam = kind === 'json_object' || kind === 'json_array'
                const isExpanded = isJsonParam && Boolean(expandedParamRows[row.id])
                const onUpdateRowVal = (val: string) =>
                  updateKvList('queryParams', (rows) =>
                    rows.map((r) =>
                      r.id === row.id
                        ? { ...r, value: val, enabled: val !== '' ? true : r.enabled }
                        : r
                    )
                  )
                return (
                  <React.Fragment key={row.id}>
                    <ParamGridRow
                      dimmed={!row.enabled}
                      enabledSlot={
                        <input
                          type="checkbox"
                          checked={row.enabled}
                          onChange={(e) =>
                            updateKvList('queryParams', (rows) =>
                              rows.map((r) => (r.id === row.id ? { ...r, enabled: e.target.checked } : r))
                            )
                          }
                          className="rounded border-slate-300 text-blue-600 cursor-pointer"
                        />
                      }
                      nameSlot={
                        row.declared ? (
                          <div className="font-mono font-semibold text-slate-800 dark:text-slate-200 flex items-center gap-1 min-w-0">
                            <span className="truncate">{row.key}</span>
                            {row.required && <span className="text-rose-500 font-bold shrink-0">*</span>}
                          </div>
                        ) : (
                          <Input
                            value={row.key}
                            onChange={(e) =>
                              updateKvList('queryParams', (rows) =>
                                rows.map((r) => (r.id === row.id ? { ...r, key: e.target.value } : r))
                              )
                            }
                            placeholder="参数名"
                            className="h-7 text-xs font-mono bg-white dark:bg-slate-900"
                          />
                        )
                      }
                      typeSlot={<ParamTypePill type={row.type} format={row.format || matchedField?.format} />}
                      valueSlot={renderKvValueControl(row, onUpdateRowVal, undefined, matchedField)}
                      descSlot={
                        <span className="truncate" title={desc}>
                          {desc}
                        </span>
                      }
                      actionSlot={
                        !row.declared ? (
                          <button
                            type="button"
                            onClick={() =>
                              updateKvList('queryParams', (rows) => rows.filter((r) => r.id !== row.id))
                            }
                            title="删除此 Query 参数"
                            className="p-1 text-slate-400 hover:text-rose-500 cursor-pointer"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        ) : null
                      }
                    />
                    {isExpanded && (
                      <ExpandedJsonParamPanel
                        row={row}
                        field={matchedField}
                        kind={kind}
                        onChange={onUpdateRowVal}
                        onClose={() => toggleExpandedParamRow(row.id)}
                      />
                    )}
                  </React.Fragment>
                )
              })}
            </ParamGridTable>
          ) : (
            <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 py-5 px-4 text-center text-xs text-slate-400">
              当前接口未声明 Query 参数，可点击右上角「添加 Query 参数」随时附加自定义查询参数。
            </div>
          )}
        </div>
      </div>
    )
  }

  if (activeTab === 'body') {
    const mediaTypes = api.request_media_types || []
    return (
      <div className="space-y-3">
        {/* Body mode radio pills + Media type quick switcher */}
        <div className="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-slate-100 dark:border-slate-800">
          <div className="flex flex-wrap items-center gap-1">
            {BODY_MODE_OPTIONS.map((opt) => (
              <button
                key={opt.mode}
                type="button"
                onClick={() => handleSelectBodyMode(opt.mode)}
                className={`px-2.5 py-1 rounded-md text-[11px] font-mono font-semibold transition-colors cursor-pointer ${
                  draft.bodyMode === opt.mode
                    ? 'bg-blue-600 text-white shadow-2xs'
                    : 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-700'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {mediaTypes.length > 0 && (
              <div className="flex items-center gap-1.5 text-[11px]">
                <span className="text-slate-400 hidden sm:inline">文档媒体类型:</span>
                <select
                  value={
                    mediaTypes.some((m) => m.media_type === draft.contentType)
                      ? draft.contentType
                      : ''
                  }
                  onChange={(e) => {
                    const found = mediaTypes.find((m) => m.media_type === e.target.value)
                    if (found) handleApplyMediaTypeSpec(found)
                  }}
                  aria-label="选择 OpenAPI 声明的请求媒体类型"
                  className="h-7 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-[11px] font-mono"
                >
                  {!mediaTypes.some((m) => m.media_type === draft.contentType) && (
                    <option value="">自定义 ({draft.contentType || 'none'})</option>
                  )}
                  {mediaTypes.map((m) => (
                    <option key={m.media_type} value={m.media_type}>
                      {m.media_type}
                    </option>
                  ))}
                </select>
              </div>
            )}

            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={onReset}
              className="h-7 px-2 text-[11px] text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200 cursor-pointer"
              title="重置为 OpenAPI 规范默认示例"
            >
              <RotateCcw className="h-3 w-3 mr-1" />
              重置示例
            </Button>
          </div>
        </div>

        {uploadError && (
          <div className="flex items-center justify-between gap-2 rounded-lg border border-rose-200 dark:border-rose-800 bg-rose-50 dark:bg-rose-950/40 px-3 py-2 text-xs text-rose-700 dark:text-rose-300">
            <span className="flex items-center gap-1.5">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" />
              {uploadError}
            </span>
            <button
              type="button"
              onClick={() => setUploadError(null)}
              className="p-0.5 hover:opacity-75 cursor-pointer"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
        )}

        {/* Mode: none */}
        {draft.bodyMode === 'none' && (
          <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 py-6 px-4 text-center space-y-2">
            <p className="text-xs text-slate-500 dark:text-slate-400">
              当前请求不携带 Request Body（{httpMethod}）。
            </p>
            {(partitions.pathFields.length > 0 || partitions.queryFields.length > 0) && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => onSwitchTab('params')}
                className="h-7 text-xs cursor-pointer"
              >
                前往 Params 配置 Path / Query 参数
              </Button>
            )}
          </div>
        )}

        {/* Mode: json (unified SchemaTreeForm for object/array/oneOf/additionalProperties + raw JSON code) */}
        {draft.bodyMode === 'json' && (
          <div className="space-y-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
              <div className="flex flex-wrap items-center gap-2">
                <div className="flex items-center rounded-md bg-slate-100 dark:bg-slate-800 p-0.5">
                  <button
                    type="button"
                    onClick={() => {
                      if (!parsedJsonState.valid) {
                        setJsonSwitchError(`当前 JSON 存在语法错误，请先修正后再切回树形表单：${parsedJsonState.error}`)
                        return
                      }
                      if (!isJsonContainer) {
                        setJsonSwitchError('当前 JSON 根节点是标量值，仅对象 { } 或数组 [ ] 支持树形表单编辑')
                        return
                      }
                      setJsonSwitchError(null)
                      onChange({ ...draft, jsonSubMode: 'form', bodyJsonError: null })
                    }}
                    className={`flex items-center gap-1 px-2 py-0.5 rounded text-[11px] font-medium cursor-pointer ${
                      draft.jsonSubMode === 'form'
                        ? 'bg-white dark:bg-slate-700 text-slate-900 dark:text-white shadow-2xs'
                        : 'text-slate-600 dark:text-slate-400'
                    }`}
                  >
                    <FileText className="h-3 w-3" />
                    树形表单
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setJsonSwitchError(null)
                      onChange({ ...draft, jsonSubMode: 'json' })
                    }}
                    className={`flex items-center gap-1 px-2 py-0.5 rounded text-[11px] font-medium cursor-pointer ${
                      draft.jsonSubMode === 'json'
                        ? 'bg-white dark:bg-slate-700 text-slate-900 dark:text-white shadow-2xs'
                        : 'text-slate-600 dark:text-slate-400'
                    }`}
                  >
                    <Code className="h-3 w-3" />
                    JSON 代码
                  </button>
                </div>

                {(activeJsonMediaSpec?.schema_type === 'array' || api.request_body_schema_type === 'array') && (
                  <Badge variant="outline" className="font-mono text-[10px] bg-slate-100 text-slate-600 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700">
                    顶层数组 [ ]
                  </Badge>
                )}
                <span className="text-slate-400 font-mono">
                  {draft.contentType || 'application/json'}
                </span>
              </div>

              <div className="flex items-center gap-3">
                {activeJsonMediaSpec?.sample !== undefined && (
                  <button
                    type="button"
                    onClick={() => {
                      setJsonSwitchError(null)
                      onChange({
                        ...draft,
                        bodyJsonText: JSON.stringify(activeJsonMediaSpec.sample, null, 2),
                        bodyJsonError: null,
                      })
                    }}
                    className="text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200 font-medium cursor-pointer"
                  >
                    填充该格式示例
                  </button>
                )}
                {draft.jsonSubMode === 'json' && (
                  <button
                    type="button"
                    onClick={() => {
                      try {
                        const parsed = JSON.parse(draft.bodyJsonText || '{}')
                        setJsonSwitchError(null)
                        onChange({
                          ...draft,
                          bodyJsonText: JSON.stringify(parsed, null, 2),
                          bodyJsonError: null,
                        })
                      } catch (e: any) {
                        onChange({ ...draft, bodyJsonError: e.message })
                      }
                    }}
                    className="text-blue-600 dark:text-blue-400 hover:underline font-medium cursor-pointer"
                  >
                    格式化 JSON
                  </button>
                )}
              </div>
            </div>

            {jsonSwitchError && (
              <div className="flex items-center justify-between gap-2 rounded-lg border border-rose-200 dark:border-rose-800 bg-rose-50 dark:bg-rose-950/30 px-3 py-1.5 text-xs text-rose-700 dark:text-rose-300">
                <span className="flex items-center gap-1.5">
                  <AlertCircle className="h-3.5 w-3.5 shrink-0" />
                  {jsonSwitchError}
                </span>
                <button
                  type="button"
                  onClick={() => setJsonSwitchError(null)}
                  className="p-0.5 hover:opacity-75 cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            )}

            {draft.jsonSubMode === 'form' && isJsonContainer ? (
              <SchemaTreeForm
                value={parsedJsonState.value}
                fields={
                  activeJsonMediaSpec?.fields && activeJsonMediaSpec.fields.length > 0
                    ? activeJsonMediaSpec.fields
                    : partitions.bodyFields
                }
                rootType={
                  Array.isArray(parsedJsonState.value) ||
                  activeJsonMediaSpec?.schema_type === 'array' ||
                  api.request_body_schema_type === 'array'
                    ? 'array'
                    : 'object'
                }
                rootItemSchema={activeJsonMediaSpec?.item_schema ?? api.request_body_item_schema}
                rootAdditionalProperties={
                  activeJsonMediaSpec?.additional_properties ?? api.request_body_additional_properties
                }
                rootVariants={activeJsonMediaSpec?.variants ?? api.request_body_variants}
                rootDiscriminator={activeJsonMediaSpec?.discriminator ?? api.request_body_discriminator}
                resetKey={`${api.api_id}:${draft.contentType}`}
                onChange={(nextVal) => {
                  setJsonSwitchError(null)
                  onChange({
                    ...draft,
                    bodyJsonText: JSON.stringify(nextVal, null, 2),
                    bodyJsonError: null,
                  })
                }}
              />
            ) : (
              <JsonCodeEditor
                value={draft.bodyJsonText}
                onChange={(txt) => {
                  let err: string | null = null
                  if (txt.trim()) {
                    try {
                      JSON.parse(txt)
                    } catch (e: any) {
                      err = e.message
                    }
                  }
                  if (!err) setJsonSwitchError(null)
                  onChange({ ...draft, bodyJsonText: txt, bodyJsonError: err })
                }}
                error={draft.bodyJsonError}
                height="240px"
                minHeight="160px"
                placeholder='支持 JSON 对象 { ... }、顶层数组 [ ... ] 或标量'
                label="JSON Body"
                showLineNumbers={true}
              />
            )}
          </div>
        )}

        {/* Mode: form-data (multipart/form-data with Text & File rows) */}
        {draft.bodyMode === 'form-data' && (
          <div className="space-y-2">
            <div className="flex items-center justify-between text-xs">
              <span className="text-[11px] text-slate-500 dark:text-slate-400">
                multipart/form-data（支持文本字段与文件混合上传，单次总上限 10 MB）
              </span>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() =>
                  updateFormDataList((rows) => [
                    ...rows,
                    { id: createCustomRowId('fd'), enabled: true, key: '', type: 'text', value: '' },
                  ])
                }
                className="h-7 px-2.5 text-[11px] gap-1 cursor-pointer"
              >
                <Plus className="h-3 w-3" />
                添加字段
              </Button>
            </div>

            {draft.bodyFormData.length > 0 ? (
              <ParamGridTable>
                {draft.bodyFormData.map((row) => {
                  const desc = row.description || (row.declared ? '—' : '自定义字段')
                  return (
                    <ParamGridRow
                      key={row.id}
                      dimmed={!row.enabled}
                      enabledSlot={
                        <input
                          type="checkbox"
                          checked={row.enabled}
                          onChange={(e) =>
                            updateFormDataList((rows) =>
                              rows.map((r) =>
                                r.id === row.id ? { ...r, enabled: e.target.checked } : r
                              )
                            )
                          }
                          className="rounded border-slate-300 text-blue-600 cursor-pointer"
                        />
                      }
                      nameSlot={
                        <div className="flex items-center gap-1 w-full min-w-0">
                          <Input
                            value={row.key}
                            onChange={(e) =>
                              updateFormDataList((rows) =>
                                rows.map((r) => (r.id === row.id ? { ...r, key: e.target.value } : r))
                              )
                            }
                            placeholder="字段名"
                            className="h-7 text-xs font-mono bg-white dark:bg-slate-900"
                          />
                          {row.required && <span className="text-rose-500 font-bold shrink-0">*</span>}
                        </div>
                      }
                      typeSlot={
                        <select
                          value={row.type}
                          onChange={(e) =>
                            updateFormDataList((rows) =>
                              rows.map((r) =>
                                r.id === row.id
                                  ? { ...r, type: e.target.value as 'text' | 'file' }
                                  : r
                              )
                            )
                          }
                          className="w-full h-7 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-1 text-[11px] font-mono"
                        >
                          <option value="text">text</option>
                          <option value="file">file</option>
                        </select>
                      }
                      valueSlot={
                        row.type === 'file' ? (
                          <div className="flex flex-wrap items-center gap-2">
                            <label className="inline-flex items-center gap-1.5 h-7 px-2.5 rounded-md border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 hover:bg-slate-100 dark:hover:bg-slate-700 text-[11px] font-medium cursor-pointer">
                              <Upload className="h-3 w-3 text-blue-600 dark:text-blue-400" />
                              <span>{row.filename ? '更换文件' : '选择文件'}</span>
                              <input
                                type="file"
                                className="hidden"
                                onChange={(e) => {
                                  void handleFormDataFilePicked(row.id, e.target.files?.[0])
                                  e.target.value = ''
                                }}
                              />
                            </label>
                            {row.filename && (
                              <span className="inline-flex items-center gap-1.5 text-[11px] font-mono text-slate-700 dark:text-slate-300 bg-blue-50/70 dark:bg-blue-950/30 border border-blue-200 dark:border-blue-800 rounded px-2 py-0.5 tabular-nums">
                                <span className="truncate max-w-[160px]">{row.filename}</span>
                                {row.fileSize !== undefined && (
                                  <span className="text-slate-400">
                                    ({formatBytes(row.fileSize)})
                                  </span>
                                )}
                                <button
                                  type="button"
                                  onClick={() =>
                                    updateFormDataList((rows) =>
                                      rows.map((r) =>
                                        r.id === row.id
                                          ? {
                                              ...r,
                                              filename: undefined,
                                              dataBase64: undefined,
                                              fileSize: undefined,
                                            }
                                          : r
                                      )
                                    )
                                  }
                                  className="text-slate-400 hover:text-rose-500 cursor-pointer"
                                >
                                  <X className="h-3 w-3" />
                                </button>
                              </span>
                            )}
                          </div>
                        ) : row.enumValues && row.enumValues.length > 0 ? (
                          <select
                            value={row.value}
                            onChange={(e) =>
                              updateFormDataList((rows) =>
                                rows.map((r) =>
                                  r.id === row.id
                                    ? { ...r, value: e.target.value, enabled: e.target.value !== '' ? true : r.enabled }
                                    : r
                                )
                              )
                            }
                            className="w-full h-7 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs font-mono"
                          >
                            <option value="">{row.required ? '-- 请选择 --' : '(未设置)'}</option>
                            {row.enumValues.map((opt) => (
                              <option key={String(opt)} value={String(opt)}>
                                {String(opt)}
                              </option>
                            ))}
                          </select>
                        ) : (
                          <Input
                            value={row.value}
                            onChange={(e) =>
                              updateFormDataList((rows) =>
                                rows.map((r) =>
                                  r.id === row.id ? { ...r, value: e.target.value } : r
                                )
                              )
                            }
                            placeholder="文本值"
                            className="h-7 text-xs font-mono bg-white dark:bg-slate-900"
                          />
                        )
                      }
                      descSlot={
                        <span className="truncate" title={desc}>
                          {desc}
                        </span>
                      }
                      actionSlot={
                        <button
                          type="button"
                          onClick={() =>
                            updateFormDataList((rows) => rows.filter((r) => r.id !== row.id))
                          }
                          title="删除行"
                          className="p-1 text-slate-400 hover:text-rose-500 cursor-pointer"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      }
                    />
                  )
                })}
              </ParamGridTable>
            ) : (
              <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 py-6 text-center text-xs text-slate-400">
                暂无 form-data 字段，点击右上角「添加字段」新增文本或文件项。
              </div>
            )}
          </div>
        )}

        {/* Mode: x-www-form-urlencoded */}
        {draft.bodyMode === 'urlencoded' && (
          <div className="space-y-2">
            <div className="flex items-center justify-between text-xs">
              <span className="text-[11px] text-slate-500 dark:text-slate-400">
                application/x-www-form-urlencoded 表单键值对
              </span>
              <div className="flex items-center gap-1.5">
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => toggleBulkMode('bodyUrlEncoded', 'ue')}
                  className="h-7 px-2 text-[11px] cursor-pointer text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200"
                >
                  {bulkMode.bodyUrlEncoded ? '表格模式' : '批量编辑'}
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={Boolean(bulkMode.bodyUrlEncoded)}
                  onClick={() =>
                    updateKvList('bodyUrlEncoded', (rows) => [
                      ...rows,
                      { id: createCustomRowId('ue'), enabled: true, key: '', value: '' },
                    ])
                  }
                  className="h-7 px-2.5 text-[11px] gap-1 cursor-pointer"
                >
                  <Plus className="h-3 w-3" />
                  添加表单项
                </Button>
              </div>
            </div>

            {bulkMode.bodyUrlEncoded ? (
              renderBulkEditor('bodyUrlEncoded', 'ue')
            ) : draft.bodyUrlEncoded.length > 0 ? (
              <ParamGridTable>
                {draft.bodyUrlEncoded.map((row) => {
                  const desc = row.description || '—'
                  return (
                    <ParamGridRow
                      key={row.id}
                      dimmed={!row.enabled}
                      enabledSlot={
                        <input
                          type="checkbox"
                          checked={row.enabled}
                          onChange={(e) =>
                            updateKvList('bodyUrlEncoded', (rows) =>
                              rows.map((r) =>
                                r.id === row.id ? { ...r, enabled: e.target.checked } : r
                              )
                            )
                          }
                          className="rounded border-slate-300 text-blue-600 cursor-pointer"
                        />
                      }
                      nameSlot={
                        <div className="flex items-center gap-1 w-full min-w-0">
                          <Input
                            value={row.key}
                            onChange={(e) =>
                              updateKvList('bodyUrlEncoded', (rows) =>
                                rows.map((r) => (r.id === row.id ? { ...r, key: e.target.value } : r))
                              )
                            }
                            placeholder="字段名"
                            className="h-7 text-xs font-mono bg-white dark:bg-slate-900"
                          />
                          {row.required && <span className="text-rose-500 font-bold shrink-0">*</span>}
                        </div>
                      }
                      typeSlot={<ParamTypePill type={row.type} />}
                      valueSlot={renderKvValueControl(row, (val) =>
                        updateKvList('bodyUrlEncoded', (rows) =>
                          rows.map((r) =>
                            r.id === row.id
                              ? { ...r, value: val, enabled: val !== '' ? true : r.enabled }
                              : r
                          )
                        )
                      )}
                      descSlot={
                        <span className="truncate" title={desc}>
                          {desc}
                        </span>
                      }
                      actionSlot={
                        <button
                          type="button"
                          onClick={() =>
                            updateKvList('bodyUrlEncoded', (rows) =>
                              rows.filter((r) => r.id !== row.id)
                            )
                          }
                          title="删除表单项"
                          className="p-1 text-slate-400 hover:text-rose-500 cursor-pointer"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      }
                    />
                  )
                })}
              </ParamGridTable>
            ) : (
              <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 py-6 text-center text-xs text-slate-400">
                暂无表单项，点击右上角「添加表单项」添加键值。
              </div>
            )}
          </div>
        )}

        {/* Mode: binary (application/octet-stream / raw file upload) */}
        {draft.bodyMode === 'binary' && (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
                Content-Type:
              </label>
              <Input
                value={draft.contentType}
                onChange={(e) => onChange({ ...draft, contentType: e.target.value })}
                placeholder="application/octet-stream"
                className="h-7 w-64 text-xs font-mono bg-white dark:bg-slate-900"
              />
              <span className="text-[11px] text-slate-400">单文件最大 10 MB</span>
            </div>

            <div
              onDragOver={(e) => {
                e.preventDefault()
                setIsDraggingFile(true)
              }}
              onDragLeave={() => setIsDraggingFile(false)}
              onDrop={(e) => {
                e.preventDefault()
                setIsDraggingFile(false)
                void handleBinaryFilePicked(e.dataTransfer.files?.[0])
              }}
              className={`rounded-xl border-2 border-dashed p-5 transition-colors ${
                isDraggingFile
                  ? 'border-blue-500 bg-blue-50/50 dark:bg-blue-950/20'
                  : 'border-slate-300 dark:border-slate-700 bg-slate-50/40 dark:bg-slate-900/40'
              }`}
            >
              <input
                ref={binaryFileInputRef}
                type="file"
                className="hidden"
                onChange={(e) => {
                  void handleBinaryFilePicked(e.target.files?.[0])
                  e.target.value = ''
                }}
              />

              {draft.bodyBinary ? (
                <div className="flex flex-wrap items-center justify-between gap-4">
                  <div className="flex items-center gap-3 min-w-0">
                    {draft.bodyBinary.contentType.startsWith('image/') &&
                    draft.bodyBinary.dataBase64 ? (
                      <img
                        src={`data:${draft.bodyBinary.contentType};base64,${draft.bodyBinary.dataBase64}`}
                        alt={draft.bodyBinary.filename}
                        className="h-12 w-12 rounded-lg object-cover border border-slate-200 dark:border-slate-700 shrink-0"
                      />
                    ) : (
                      <div className="h-12 w-12 rounded-lg bg-blue-50 dark:bg-blue-950/50 border border-blue-200 dark:border-blue-800 flex items-center justify-center shrink-0">
                        <FileUp className="h-5 w-5 text-blue-600 dark:text-blue-400" />
                      </div>
                    )}
                    <div className="min-w-0 space-y-0.5">
                      <div className="text-xs font-semibold text-slate-800 dark:text-slate-100 truncate">
                        {draft.bodyBinary.filename}
                      </div>
                      <div className="text-[11px] font-mono text-slate-500 dark:text-slate-400 tabular-nums">
                        {draft.bodyBinary.contentType} · {formatBytes(draft.bodyBinary.fileSize)}
                      </div>
                    </div>
                  </div>
                  <div className="flex items-center gap-2 shrink-0">
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={() => binaryFileInputRef.current?.click()}
                      className="h-7 text-xs cursor-pointer"
                    >
                      更换文件
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      onClick={() => onChange({ ...draft, bodyBinary: null })}
                      className="h-7 text-xs text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/40 cursor-pointer"
                    >
                      移除
                    </Button>
                  </div>
                </div>
              ) : (
                <div className="flex flex-col items-center justify-center gap-2 text-center">
                  <div className="h-10 w-10 rounded-full bg-blue-50 dark:bg-blue-950/50 flex items-center justify-center text-blue-600 dark:text-blue-400">
                    <ImageIcon className="h-5 w-5" />
                  </div>
                  <div className="text-xs font-semibold text-slate-700 dark:text-slate-200">
                    拖拽二进制文件到此处，或点击选择本地文件上传
                  </div>
                  <p className="text-[11px] text-slate-400">
                    将以原始二进制流直接作为 HTTP Body 发送（如图片、PDF、音频或 application/octet-stream）
                  </p>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => binaryFileInputRef.current?.click()}
                    className="h-8 text-xs mt-1 gap-1.5 cursor-pointer"
                  >
                    <Upload className="h-3.5 w-3.5" />
                    选择文件
                  </Button>
                </div>
              )}
            </div>
          </div>
        )}

        {/* Mode: raw (XML / Text / HTML / custom text) */}
        {draft.bodyMode === 'raw' && (
          <div className="space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <div className="flex items-center gap-2">
                <span className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
                  媒体类型:
                </span>
                <select
                  value={
                    RAW_CONTENT_TYPES.some((c) => c.value === draft.contentType)
                      ? draft.contentType
                      : '__custom__'
                  }
                  onChange={(e) => {
                    if (e.target.value !== '__custom__') {
                      onChange({ ...draft, contentType: e.target.value })
                    }
                  }}
                  className="h-7 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-[11px] font-mono"
                >
                  {RAW_CONTENT_TYPES.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                  {!RAW_CONTENT_TYPES.some((c) => c.value === draft.contentType) && (
                    <option value="__custom__">自定义: {draft.contentType}</option>
                  )}
                </select>
                <Input
                  value={draft.contentType}
                  onChange={(e) => onChange({ ...draft, contentType: e.target.value })}
                  placeholder="如 application/xml"
                  className="h-7 w-44 text-[11px] font-mono bg-white dark:bg-slate-900"
                />
              </div>

              {mediaTypes.some((m) => m.body_mode === 'raw' && typeof m.sample === 'string') && (
                <button
                  type="button"
                  onClick={() => {
                    const matched =
                      mediaTypes.find(
                        (m) => m.media_type === draft.contentType && typeof m.sample === 'string'
                      ) || mediaTypes.find((m) => m.body_mode === 'raw' && typeof m.sample === 'string')
                    if (matched && typeof matched.sample === 'string') {
                      onChange({ ...draft, bodyRawText: matched.sample })
                    }
                  }}
                  className="text-[11px] text-blue-600 dark:text-blue-400 hover:underline cursor-pointer"
                >
                  载入 XML / Raw 示例
                </button>
              )}
            </div>

            <textarea
              rows={9}
              value={draft.bodyRawText}
              onChange={(e) => onChange({ ...draft, bodyRawText: e.target.value })}
              placeholder="输入原始请求体文本（XML / Plain Text / HTML 等）..."
              className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 p-3 text-xs font-mono text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-1 focus:ring-blue-500 leading-relaxed"
            />
          </div>
        )}
      </div>
    )
  }

  if (activeTab === 'headers') {
    return (
      <div className="space-y-4">
        <datalist id="openapi-common-headers">
          {COMMON_HEADER_SUGGESTIONS.map((h) => (
            <option key={h} value={h} />
          ))}
        </datalist>

        {/* Editable Declared + Custom Headers */}
        <div className="space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
            <span className="font-semibold text-slate-700 dark:text-slate-300">
              请求头 (Custom &amp; OpenAPI Headers)
            </span>
            <div className="flex items-center gap-1.5">
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => toggleBulkMode('headers', 'h')}
                className="h-7 px-2 text-[11px] cursor-pointer text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200"
              >
                {bulkMode.headers ? '表格模式' : '批量编辑'}
              </Button>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={Boolean(bulkMode.headers)}
                onClick={() =>
                  updateKvList('headers', (rows) => [
                    ...rows,
                    { id: createCustomRowId('h'), enabled: true, key: '', value: '' },
                  ])
                }
                className="h-7 px-2.5 text-[11px] gap-1 cursor-pointer"
              >
                <Plus className="h-3 w-3" />
                添加 Header
              </Button>
            </div>
          </div>

          {bulkMode.headers ? (
            renderBulkEditor('headers', 'h')
          ) : draft.headers.length > 0 ? (
            <ParamGridTable>
              {draft.headers.map((row) => {
                const desc = row.description || (row.declared ? '—' : '自定义请求头')
                const matchedField = headerFieldsByName.get(row.key)
                const kind = inferParamFieldKind(row, matchedField)
                const isJsonParam = kind === 'json_object' || kind === 'json_array'
                const isExpanded = isJsonParam && Boolean(expandedParamRows[row.id])
                const onUpdateRowVal = (val: string) =>
                  updateKvList('headers', (rows) =>
                    rows.map((r) =>
                      r.id === row.id
                        ? { ...r, value: val, enabled: val !== '' ? true : r.enabled }
                        : r
                    )
                  )
                return (
                  <React.Fragment key={row.id}>
                    <ParamGridRow
                      dimmed={!row.enabled}
                      enabledSlot={
                        <input
                          type="checkbox"
                          checked={row.enabled}
                          onChange={(e) =>
                            updateKvList('headers', (rows) =>
                              rows.map((r) => (r.id === row.id ? { ...r, enabled: e.target.checked } : r))
                            )
                          }
                          className="rounded border-slate-300 text-blue-600 cursor-pointer"
                        />
                      }
                      nameSlot={
                        row.declared ? (
                          <div className="font-mono font-semibold text-slate-800 dark:text-slate-200 flex items-center gap-1 min-w-0">
                            <span className="truncate">{row.key}</span>
                            {row.required && <span className="text-rose-500 font-bold shrink-0">*</span>}
                          </div>
                        ) : (
                          <Input
                            list="openapi-common-headers"
                            value={row.key}
                            onChange={(e) =>
                              updateKvList('headers', (rows) =>
                                rows.map((r) => (r.id === row.id ? { ...r, key: e.target.value } : r))
                              )
                            }
                            placeholder="如 X-Request-Id"
                            className="h-7 text-xs font-mono bg-white dark:bg-slate-900"
                          />
                        )
                      }
                      typeSlot={<ParamTypePill type={row.type} format={row.format || matchedField?.format} />}
                      valueSlot={renderKvValueControl(row, onUpdateRowVal, undefined, matchedField)}
                      descSlot={
                        <span className="truncate" title={desc}>
                          {desc}
                        </span>
                      }
                      actionSlot={
                        !row.declared ? (
                          <button
                            type="button"
                            onClick={() =>
                              updateKvList('headers', (rows) => rows.filter((r) => r.id !== row.id))
                            }
                            title="删除 Header"
                            className="p-1 text-slate-400 hover:text-rose-500 cursor-pointer"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        ) : null
                      }
                    />
                    {isExpanded && (
                      <ExpandedJsonParamPanel
                        row={row}
                        field={matchedField}
                        kind={kind}
                        onChange={onUpdateRowVal}
                        onClose={() => toggleExpandedParamRow(row.id)}
                      />
                    )}
                  </React.Fragment>
                )
              })}
            </ParamGridTable>
          ) : (
            <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 py-4 px-4 text-center text-xs text-slate-400">
              尚未添加自定义请求头，点击右上角「添加 Header」可在发包时附带任意 HTTP Header。
            </div>
          )}
        </div>

        {/* Auto-injected system / auth headers */}
        <div className="space-y-1.5">
          <span className="text-[11px] font-semibold text-slate-500 dark:text-slate-400">
            自动注入的系统与鉴权请求头（执行时由网关拼装）
          </span>
          <ParamGridTable subtle>
            {effectiveAutoHeaders.map((h) => (
              <ParamGridRow
                key={h.key}
                enabledSlot={
                  <input
                    type="checkbox"
                    checked
                    readOnly
                    disabled
                    className="rounded border-slate-300 opacity-60 cursor-not-allowed"
                  />
                }
                nameSlot={
                  <span className="font-mono font-semibold text-slate-700 dark:text-slate-200 truncate">
                    {h.key}
                  </span>
                }
                typeSlot={<ParamTypePill type="string" />}
                valueSlot={
                  <span
                    className="block font-mono text-blue-600 dark:text-blue-400 truncate px-1"
                    title={h.value}
                  >
                    {h.value}
                  </span>
                }
                descSlot={
                  <span className="truncate" title={h.desc}>
                    {h.desc}
                  </span>
                }
                actionSlot={
                  <span className="text-[10px] text-slate-400 dark:text-slate-500 select-none">
                    自动
                  </span>
                }
              />
            ))}
          </ParamGridTable>
        </div>
      </div>
    )
  }

  if (activeTab === 'cookies') {
    return (
      <div className="space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="flex items-center gap-2">
            <span className="font-semibold text-slate-700 dark:text-slate-300">
              Cookies 请求参数
            </span>
            <span className="text-[11px] text-slate-400 dark:text-slate-500">
              启用项将在发包时自动组装为 HTTP Cookie 请求头
            </span>
          </div>
          <div className="flex items-center gap-1.5">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => toggleBulkMode('cookies', 'c')}
              className="h-7 px-2 text-[11px] cursor-pointer text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200"
            >
              {bulkMode.cookies ? '表格模式' : '批量编辑'}
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={Boolean(bulkMode.cookies)}
              onClick={() =>
                updateKvList('cookies', (rows) => [
                  ...rows,
                  { id: createCustomRowId('c'), enabled: true, key: '', value: '' },
                ])
              }
              className="h-7 px-2.5 text-[11px] gap-1 cursor-pointer"
            >
              <Plus className="h-3 w-3" />
              添加 Cookie
            </Button>
          </div>
        </div>

        {bulkMode.cookies ? (
          renderBulkEditor('cookies', 'c')
        ) : draft.cookies.length > 0 ? (
          <ParamGridTable>
            {draft.cookies.map((row) => {
              const desc = row.description || (row.declared ? 'OpenAPI Cookie 参数' : '自定义 Cookie')
              const matchedField = cookieFieldsByName.get(row.key)
              const kind = inferParamFieldKind(row, matchedField)
              const isJsonParam = kind === 'json_object' || kind === 'json_array'
              const isExpanded = isJsonParam && Boolean(expandedParamRows[row.id])
              const onUpdateRowVal = (val: string) =>
                updateKvList('cookies', (rows) =>
                  rows.map((r) =>
                    r.id === row.id
                      ? { ...r, value: val, enabled: val !== '' ? true : r.enabled }
                      : r
                  )
                )
              return (
                <React.Fragment key={row.id}>
                  <ParamGridRow
                    dimmed={!row.enabled}
                    enabledSlot={
                      <input
                        type="checkbox"
                        checked={row.enabled}
                        onChange={(e) =>
                          updateKvList('cookies', (rows) =>
                            rows.map((r) => (r.id === row.id ? { ...r, enabled: e.target.checked } : r))
                          )
                        }
                        className="rounded border-slate-300 text-blue-600 cursor-pointer"
                      />
                    }
                    nameSlot={
                      <Input
                        value={row.key}
                        onChange={(e) =>
                          updateKvList('cookies', (rows) =>
                            rows.map((r) => (r.id === row.id ? { ...r, key: e.target.value } : r))
                          )
                        }
                        placeholder="如 session_id"
                        className="h-7 text-xs font-mono bg-white dark:bg-slate-900"
                      />
                    }
                    typeSlot={<ParamTypePill type={row.type} format={row.format || matchedField?.format} />}
                    valueSlot={renderKvValueControl(row, onUpdateRowVal, undefined, matchedField)}
                    descSlot={
                      <span className="truncate" title={desc}>
                        {desc}
                      </span>
                    }
                    actionSlot={
                      <button
                        type="button"
                        onClick={() =>
                          updateKvList('cookies', (rows) => rows.filter((r) => r.id !== row.id))
                        }
                        title="删除 Cookie"
                        className="p-1 text-slate-400 hover:text-rose-500 cursor-pointer"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    }
                  />
                  {isExpanded && (
                    <ExpandedJsonParamPanel
                      row={row}
                      field={matchedField}
                      kind={kind}
                      onChange={onUpdateRowVal}
                      onClose={() => toggleExpandedParamRow(row.id)}
                    />
                  )}
                </React.Fragment>
              )
            })}
          </ParamGridTable>
        ) : (
          <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 py-6 text-center text-xs text-slate-400">
            当前接口未声明 Cookie 参数，可点击右上角「添加 Cookie」手动附带会话 Cookie。
          </div>
        )}
      </div>
    )
  }

  // activeTab === 'auth'
  const securityReqs = api.security_requirements || []
  return (
    <div className="space-y-4">
      {securityReqs.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5 text-xs">
          <span className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
            OpenAPI 规范声明鉴权要求：
          </span>
          {securityReqs.map((req, idx) => {
            if (req && typeof req === 'object' && 'name' in req && typeof req.name === 'string') {
              const schemeMeta = [req.type, req.scheme || req.in].filter(Boolean).join('/')
              const scopes = Array.isArray(req.scopes) ? req.scopes : []
              return (
                <Badge
                  key={`${idx}-${req.name}`}
                  variant="outline"
                  className="font-mono text-[10px] bg-blue-50/70 text-blue-700 border-blue-200 dark:bg-blue-950/40 dark:text-blue-300 dark:border-blue-800"
                >
                  {req.name}
                  {schemeMeta ? ` · ${schemeMeta}` : ''}
                  {scopes.length > 0 ? ` (${scopes.join(', ')})` : ''}
                </Badge>
              )
            }
            return Object.entries(req as Record<string, string[]>).map(([schemeName, scopes]) => (
              <Badge
                key={`${idx}-${schemeName}`}
                variant="outline"
                className="font-mono text-[10px] bg-blue-50/70 text-blue-700 border-blue-200 dark:bg-blue-950/40 dark:text-blue-300 dark:border-blue-800"
              >
                {schemeName}
                {Array.isArray(scopes) && scopes.length > 0 ? ` (${scopes.join(', ')})` : ''}
              </Badge>
            ))
          })}
        </div>
      )}

      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 items-start">
        <div className="space-y-1">
          <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400 flex items-center gap-1">
            <KeyRound className="h-3.5 w-3.5" />
            本次请求鉴权策略
          </label>
          <select
            value={draft.auth.mode}
            onChange={(e) =>
              onChange({
                ...draft,
                auth: { ...draft.auth, mode: e.target.value as OpenApiAuthMode },
              })
            }
            className="w-full h-9 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 text-xs"
          >
            <option value="inherit">继承服务当前环境鉴权（推荐）</option>
            <option value="none">无鉴权（本次忽略环境鉴权）</option>
            <option value="bearer">Bearer Token（本次临时覆盖）</option>
            <option value="api_key">API Key（本次临时覆盖）</option>
            <option value="basic">Basic Auth（本次临时覆盖）</option>
            <option value="headers">自定义认证头 Headers（本次临时覆盖）</option>
          </select>
        </div>

        {draft.auth.mode === 'inherit' && (
          <div className="sm:col-span-2 rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-900/60 p-3 text-xs space-y-2">
            <div className="flex items-center gap-1.5 font-semibold text-slate-700 dark:text-slate-200">
              <ShieldCheck className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />
              <span>
                当前继承环境：{activeEnv?.name || '默认环境'}
                {activeEnv?.tag ? ` [${activeEnv.tag}]` : ''}
              </span>
            </div>
            <p className="text-[11px] text-slate-500 dark:text-slate-400">
              鉴权方式：<span className="font-mono font-semibold">{(activeEnv?.auth_type || 'none').toUpperCase()}</span>
              {activeEnv?.auth_type && activeEnv.auth_type !== 'none'
                ? activeEnv.has_credentials
                  ? ' · 加密 Vault 凭据已就绪，发包时自动在服务端注入'
                  : ' · 尚未在「服务管理」中配置凭据'
                : ' · 该环境未启用鉴权'}
            </p>
            {supportsTokenCache && (
              <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-slate-200/70 dark:border-slate-800 text-[11px]">
                <span className="text-slate-600 dark:text-slate-300 font-mono">
                  {tokenCacheStatus.loading
                    ? '正在检查 Token 缓存...'
                    : tokenCacheStatus.error
                    ? tokenCacheStatus.error
                    : tokenCacheStatus.cached && tokenCacheStatus.entries.length > 0
                    ? `Token 缓存有效 · 剩余 ${tokenCacheStatus.entries[0].remaining_seconds}s`
                    : '尚未缓存 Token（首次请求时自动换票）'}
                </span>
                <div className="flex items-center gap-1.5">
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    onClick={() => void refreshTokenCache()}
                    disabled={tokenCacheStatus.loading}
                    className="h-6 px-2 text-[11px] gap-1 cursor-pointer"
                  >
                    <RefreshCw className={`h-3 w-3 ${tokenCacheStatus.loading ? 'animate-spin' : ''}`} />
                    刷新
                  </Button>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => void handleClearTokenCache()}
                    disabled={clearingTokenCache || !tokenCacheStatus.cached}
                    className="h-6 px-2 text-[11px] cursor-pointer"
                  >
                    {clearingTokenCache ? '清除中...' : '清除缓存 / 重新换票'}
                  </Button>
                </div>
              </div>
            )}
          </div>
        )}

        {draft.auth.mode === 'none' && (
          <div className="sm:col-span-2 rounded-lg border border-amber-200 dark:border-amber-800 bg-amber-50/60 dark:bg-amber-950/20 p-3 text-xs text-amber-800 dark:text-amber-300">
            本次调用将不附加服务环境的认证请求头或 Query 密钥（适合测试 401/403 未授权场景）。
          </div>
        )}

        {draft.auth.mode === 'bearer' && (
          <div className="sm:col-span-2 space-y-1">
            <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
              临时 Bearer Token
            </label>
            <Input
              type="password"
              value={draft.auth.token || ''}
              onChange={(e) =>
                onChange({ ...draft, auth: { ...draft.auth, token: e.target.value } })
              }
              placeholder="输入临时调试 Token（仅内存保留，不写入 localStorage）"
              className="h-9 text-xs font-mono bg-white dark:bg-slate-900"
            />
          </div>
        )}

        {draft.auth.mode === 'api_key' && (
          <div className="sm:col-span-2 grid grid-cols-1 sm:grid-cols-3 gap-2">
            <select
              value={draft.auth.apiKeyIn || 'header'}
              onChange={(e) =>
                onChange({
                  ...draft,
                  auth: { ...draft.auth, apiKeyIn: e.target.value as 'header' | 'query' },
                })
              }
              className="h-9 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs"
            >
              <option value="header">Header 传递</option>
              <option value="query">Query 传递</option>
            </select>
            <Input
              value={draft.auth.apiKeyName || 'X-API-Key'}
              onChange={(e) =>
                onChange({ ...draft, auth: { ...draft.auth, apiKeyName: e.target.value } })
              }
              placeholder="api_key / X-API-Key"
              className="h-9 text-xs font-mono bg-white dark:bg-slate-900"
            />
            <Input
              type="password"
              value={draft.auth.apiKeyValue || ''}
              onChange={(e) =>
                onChange({ ...draft, auth: { ...draft.auth, apiKeyValue: e.target.value } })
              }
              placeholder="临时 API Key 值"
              className="h-9 text-xs font-mono bg-white dark:bg-slate-900"
            />
          </div>
        )}

        {draft.auth.mode === 'basic' && (
          <div className="sm:col-span-2 grid grid-cols-2 gap-2">
            <Input
              value={draft.auth.username || ''}
              onChange={(e) =>
                onChange({ ...draft, auth: { ...draft.auth, username: e.target.value } })
              }
              placeholder="用户名"
              className="h-9 text-xs bg-white dark:bg-slate-900"
            />
            <Input
              type="password"
              value={draft.auth.password || ''}
              onChange={(e) =>
                onChange({ ...draft, auth: { ...draft.auth, password: e.target.value } })
              }
              placeholder="密码"
              className="h-9 text-xs bg-white dark:bg-slate-900"
            />
          </div>
        )}

        {draft.auth.mode === 'headers' && (
          <div className="sm:col-span-2 space-y-2">
            <div className="flex items-center justify-between text-[11px]">
              <span className="font-semibold text-slate-600 dark:text-slate-400">
                临时自定义认证请求头（仅内存保留）
              </span>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() =>
                  onChange({
                    ...draft,
                    auth: {
                      ...draft.auth,
                      headers: [
                        ...(draft.auth.headers || []),
                        { id: createCustomRowId('ah'), enabled: true, key: '', value: '' },
                      ],
                    },
                  })
                }
                className="h-6 px-2 text-[11px] gap-1 cursor-pointer"
              >
                <Plus className="h-3 w-3" />
                添加请求头
              </Button>
            </div>
            {(draft.auth.headers || []).length > 0 ? (
              <div className="rounded-lg border border-slate-200 dark:border-slate-800 divide-y divide-slate-100 dark:divide-slate-800 bg-white dark:bg-slate-900">
                {(draft.auth.headers || []).map((row) => (
                  <div key={row.id} className="flex items-center gap-2 px-2.5 py-1.5">
                    <input
                      type="checkbox"
                      checked={row.enabled}
                      onChange={(e) =>
                        onChange({
                          ...draft,
                          auth: {
                            ...draft.auth,
                            headers: (draft.auth.headers || []).map((r) =>
                              r.id === row.id ? { ...r, enabled: e.target.checked } : r
                            ),
                          },
                        })
                      }
                      className="rounded border-slate-300 text-blue-600 cursor-pointer shrink-0"
                    />
                    <Input
                      value={row.key}
                      onChange={(e) =>
                        onChange({
                          ...draft,
                          auth: {
                            ...draft.auth,
                            headers: (draft.auth.headers || []).map((r) =>
                              r.id === row.id ? { ...r, key: e.target.value } : r
                            ),
                          },
                        })
                      }
                      placeholder="Header 名，如 X-Auth-Token"
                      className="h-7 flex-1 text-xs font-mono"
                    />
                    <Input
                      type="password"
                      value={row.value}
                      onChange={(e) =>
                        onChange({
                          ...draft,
                          auth: {
                            ...draft.auth,
                            headers: (draft.auth.headers || []).map((r) =>
                              r.id === row.id ? { ...r, value: e.target.value } : r
                            ),
                          },
                        })
                      }
                      placeholder="Header 值（掩码）"
                      className="h-7 flex-1 text-xs font-mono"
                    />
                    <button
                      type="button"
                      onClick={() =>
                        onChange({
                          ...draft,
                          auth: {
                            ...draft.auth,
                            headers: (draft.auth.headers || []).filter((r) => r.id !== row.id),
                          },
                        })
                      }
                      className="p-1 text-slate-400 hover:text-rose-500 cursor-pointer shrink-0"
                      title="删除"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            ) : (
              <div className="rounded-lg border border-dashed border-slate-200 dark:border-slate-800 py-3 text-center text-[11px] text-slate-400">
                点击右上角「添加请求头」填写本次调试使用的临时认证 Header。
              </div>
            )}
          </div>
        )}
      </div>

      {draft.auth.mode !== 'inherit' && (
        <p className="text-[11px] text-slate-400 dark:text-slate-500">
          安全说明：临时覆盖凭据仅用于当前标签页本次调试，不会修改服务环境的加密 Vault 配置，也不会持久化到浏览器本地存储。
        </p>
      )}
    </div>
  )
}
