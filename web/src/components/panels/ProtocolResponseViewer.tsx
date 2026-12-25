import React, { useEffect, useMemo, useState } from 'react'
import {
  Braces,
  Check,
  Copy,
  Download,
  Eye,
  FileCode,
  FileDown,
  Search,
  Trash2,
  WrapText,
  X,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { JsonCodeEditor } from '@/components/common/JsonCodeEditor'
import { copyText } from '@/lib/clipboard'
import { extractJsonLeafEntries, queryJsonResponse } from '@/lib/response-filter'
import type { ClassifiedInvokeResponse } from '@/lib/workbench-protocol'

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

function base64ToBlob(base64: string, contentType: string): Blob {
  let binary = ''
  try {
    binary = atob(base64)
  } catch {
    throw new Error('响应 Base64 内容格式无效，无法解码下载')
  }
  const len = binary.length
  const bytes = new Uint8Array(len)
  for (let i = 0; i < len; i++) {
    bytes[i] = binary.charCodeAt(i)
  }
  return new Blob([bytes], { type: contentType || 'application/octet-stream' })
}

function downloadBlob(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename || 'response.bin'
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

function downloadBase64File(base64: string, contentType: string, filename: string): string | null {
  try {
    downloadBlob(base64ToBlob(base64, contentType), filename)
    return null
  } catch (err) {
    return err instanceof Error ? err.message : '文件解码失败，无法下载'
  }
}

function downloadTextFile(text: string, contentType: string, filename: string) {
  downloadBlob(new Blob([text], { type: contentType }), filename)
}

export interface ProtocolResponseViewerProps {
  responseInfo: ClassifiedInvokeResponse
  rawFallback: any
  apiName?: string
  onClear?: () => void
  onExtractVariable?: (suggestedKey: string, value: string, sourcePath: string) => void
}

const PdfInlinePreview: React.FC<{
  base64: string
  contentType: string
  filename: string
  sizeBytes?: number
}> = ({ base64, contentType, filename, sizeBytes }) => {
  const [blobUrl, setBlobUrl] = useState<string>('')
  const [decodeError, setDecodeError] = useState<string>('')

  useEffect(() => {
    let url = ''
    try {
      const blob = base64ToBlob(base64, contentType || 'application/pdf')
      url = URL.createObjectURL(blob)
      setBlobUrl(url)
      setDecodeError('')
    } catch (err) {
      setBlobUrl('')
      setDecodeError(err instanceof Error ? err.message : 'PDF Base64 解码失败')
    }
    return () => {
      if (url) URL.revokeObjectURL(url)
    }
  }, [base64, contentType])

  return (
    <div className="flex-1 min-h-0 flex flex-col gap-2 h-full font-sans">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 px-3 py-1.5 text-xs">
        <div className="flex items-center gap-2 tabular-nums">
          <Badge variant="outline" className="font-mono text-[10px]">
            application/pdf
          </Badge>
          <span className="font-mono text-slate-700 dark:text-slate-300">{filename}</span>
          {sizeBytes !== undefined && (
            <span className="text-slate-400">{formatBytes(sizeBytes)}</span>
          )}
        </div>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={Boolean(decodeError)}
          onClick={() => {
            const errMsg = downloadBase64File(base64, contentType || 'application/pdf', filename)
            if (errMsg) setDecodeError(errMsg)
          }}
          className="h-7 text-xs gap-1.5 cursor-pointer"
        >
          <Download className="h-3.5 w-3.5" />
          下载 PDF
        </Button>
      </div>
      {decodeError ? (
        <div className="flex-1 min-h-[160px] flex items-center justify-center rounded-xl border border-rose-200 dark:border-rose-900/60 bg-rose-50/70 dark:bg-rose-950/30 p-4 text-xs text-rose-700 dark:text-rose-300">
          {decodeError}
        </div>
      ) : blobUrl ? (
        <iframe
          title={`PDF 预览: ${filename}`}
          src={blobUrl}
          className="flex-1 w-full min-h-[240px] rounded-xl border border-slate-200 dark:border-slate-800 bg-white"
        />
      ) : null}
    </div>
  )
}

export const ProtocolResponseViewer: React.FC<ProtocolResponseViewerProps> = ({
  responseInfo,
  rawFallback,
  apiName,
  onClear,
  onExtractVariable,
}) => {
  const [htmlViewMode, setHtmlViewMode] = useState<'source' | 'preview'>('source')
  const [filterQuery, setFilterQuery] = useState('')
  const [lineWrap, setLineWrap] = useState(false)
  const [copied, setCopied] = useState(false)
  const [showExtract, setShowExtract] = useState(false)
  const [extractSearch, setExtractSearch] = useState('')

  const kind = responseInfo.responseKind
  const contentType = responseInfo.responseContentType || ''
  const base64 = responseInfo.responseBase64
  const filename = responseInfo.responseFilename || 'download.bin'
  const sizeBytes = responseInfo.responseSizeBytes

  // Reset transient filter popover when response changes
  useEffect(() => {
    setShowExtract(false)
  }, [responseInfo.prettyPayload])

  const parsedJson = useMemo(() => {
    if (kind === 'image' || kind === 'binary' || kind === 'empty' || kind === 'html' || kind === 'xml' || kind === 'text') {
      return { isJson: false, data: null as any }
    }
    const raw = responseInfo.prettyPayload ?? rawFallback
    if (raw && typeof raw === 'object') {
      return { isJson: true, data: raw }
    }
    if (typeof raw === 'string') {
      try {
        return { isJson: true, data: JSON.parse(raw) }
      } catch {
        return { isJson: false, data: null }
      }
    }
    return { isJson: false, data: null }
  }, [kind, responseInfo.prettyPayload, rawFallback])

  const queryOutcome = useMemo(() => {
    if (!parsedJson.isJson || !filterQuery.trim()) {
      return { result: parsedJson.data, matched: false, error: undefined }
    }
    return queryJsonResponse(parsedJson.data, filterQuery)
  }, [parsedJson, filterQuery])

  const leafEntries = useMemo(() => {
    if (!showExtract || !parsedJson.isJson) return []
    return extractJsonLeafEntries(parsedJson.data, 120)
  }, [showExtract, parsedJson])

  const filteredLeaves = useMemo(() => {
    const q = extractSearch.trim().toLowerCase()
    if (!q) return leafEntries
    return leafEntries.filter(
      (e) =>
        e.path.toLowerCase().includes(q) ||
        e.suggestedKey.toLowerCase().includes(q) ||
        e.value.toLowerCase().includes(q)
    )
  }, [leafEntries, extractSearch])

  const safeSlug = (apiName || 'response').replace(/[^a-zA-Z0-9_-]+/g, '_').slice(0, 40) || 'response'

  const handleCopyText = async (text: string) => {
    const ok = await copyText(text)
    if (ok) {
      setCopied(true)
      setTimeout(() => setCopied(false), 1600)
    }
  }

  // 1. Image response preview
  if (kind === 'image' && base64) {
    const imgSrc = `data:${contentType || 'image/png'};base64,${base64}`
    return (
      <div className="flex-1 min-h-0 flex flex-col gap-3 overflow-auto font-sans">
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 px-3 py-2 text-xs">
          <div className="flex items-center gap-2 tabular-nums">
            <Badge variant="outline" className="font-mono text-[10px]">
              {contentType || 'image/*'}
            </Badge>
            <span className="font-mono text-slate-700 dark:text-slate-300">{filename}</span>
            {sizeBytes !== undefined && (
              <span className="text-slate-400">{formatBytes(sizeBytes)}</span>
            )}
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => downloadBase64File(base64, contentType || 'image/png', filename)}
            className="h-7 text-xs gap-1.5 cursor-pointer"
          >
            <Download className="h-3.5 w-3.5" />
            下载图片
          </Button>
        </div>
        <div className="flex-1 min-h-[160px] rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-100/80 dark:bg-slate-900 p-4 flex items-center justify-center overflow-auto">
          <img
            src={imgSrc}
            alt={filename}
            className="max-w-full max-h-[360px] rounded shadow-sm object-contain"
          />
        </div>
      </div>
    )
  }

  // 2. Inline PDF preview
  if (kind === 'binary' && base64 && contentType.toLowerCase().includes('pdf')) {
    return (
      <PdfInlinePreview
        base64={base64}
        contentType={contentType}
        filename={filename.endsWith('.pdf') ? filename : `${filename}.pdf`}
        sizeBytes={sizeBytes}
      />
    )
  }

  // 3. Binary file download card
  if (kind === 'binary' && base64) {
    return (
      <div className="flex-1 min-h-0 flex flex-col items-center justify-center rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-6 gap-3 font-sans text-center">
        <div className="h-12 w-12 rounded-2xl bg-blue-50 dark:bg-blue-950/50 border border-blue-200 dark:border-blue-800 flex items-center justify-center text-blue-600 dark:text-blue-400">
          <FileDown className="h-6 w-6" />
        </div>
        <div className="space-y-1">
          <div className="text-sm font-semibold text-slate-800 dark:text-slate-100">{filename}</div>
          <div className="text-xs font-mono text-slate-500 dark:text-slate-400 tabular-nums">
            {contentType || 'application/octet-stream'}
            {sizeBytes !== undefined ? ` · ${formatBytes(sizeBytes)}` : ''}
          </div>
        </div>
        <Button
          type="button"
          size="sm"
          onClick={() =>
            downloadBase64File(base64, contentType || 'application/octet-stream', filename)
          }
          className="h-8 px-4 text-xs gap-1.5 bg-blue-600 hover:bg-blue-700 text-white cursor-pointer"
        >
          <Download className="h-3.5 w-3.5" />
          下载二进制响应文件
        </Button>
      </div>
    )
  }

  // 4. Empty body (e.g. 204 No Content)
  if (kind === 'empty') {
    return (
      <div className="flex-1 min-h-0 flex items-center justify-center rounded-xl border border-dashed border-slate-200 dark:border-slate-800 text-xs text-slate-400 font-sans">
        服务端返回空响应体（0 B）。
      </div>
    )
  }

  // 5. HTML response (source or sandboxed iframe preview)
  if (kind === 'html' && typeof responseInfo.prettyPayload === 'string') {
    return (
      <div className="flex-1 min-h-0 flex flex-col gap-2 h-full">
        <div className="flex items-center justify-between text-xs font-sans shrink-0">
          <Badge variant="outline" className="font-mono text-[10px]">
            {contentType || 'text/html'}
          </Badge>
          <div className="flex items-center gap-2">
            <div className="flex items-center rounded-md bg-slate-100 dark:bg-slate-800 p-0.5 text-[11px]">
              <button
                type="button"
                onClick={() => setHtmlViewMode('source')}
                className={`flex items-center gap-1 px-2 py-0.5 rounded cursor-pointer ${
                  htmlViewMode === 'source'
                    ? 'bg-white dark:bg-slate-700 text-slate-900 dark:text-white font-semibold shadow-2xs'
                    : 'text-slate-600 dark:text-slate-400'
                }`}
              >
                <FileCode className="h-3 w-3" />
                源码
              </button>
              <button
                type="button"
                onClick={() => setHtmlViewMode('preview')}
                className={`flex items-center gap-1 px-2 py-0.5 rounded cursor-pointer ${
                  htmlViewMode === 'preview'
                    ? 'bg-white dark:bg-slate-700 text-slate-900 dark:text-white font-semibold shadow-2xs'
                    : 'text-slate-600 dark:text-slate-400'
                }`}
              >
                <Eye className="h-3 w-3" />
                沙箱预览
              </button>
            </div>
            <button
              type="button"
              onClick={() => downloadTextFile(responseInfo.prettyPayload, 'text/html;charset=utf-8', `${safeSlug}.html`)}
              className="p-1 rounded text-slate-500 hover:text-slate-800 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
              title="下载 HTML 文件"
            >
              <Download className="h-3.5 w-3.5" />
            </button>
            {onClear && (
              <button
                type="button"
                onClick={onClear}
                className="p-1 rounded text-slate-500 hover:text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/30 cursor-pointer"
                title="清空响应"
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </div>
        {htmlViewMode === 'preview' ? (
          <iframe
            title="HTML 响应沙箱预览"
            sandbox=""
            srcDoc={responseInfo.prettyPayload}
            className="flex-1 w-full min-h-[180px] rounded-xl border border-slate-200 dark:border-slate-800 bg-white"
          />
        ) : (
          <pre
            className={`flex-1 min-h-[160px] overflow-auto rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-3 text-xs font-mono text-slate-800 dark:text-slate-200 ${
              lineWrap ? 'whitespace-pre-wrap break-all' : 'whitespace-pre'
            }`}
          >
            {responseInfo.prettyPayload}
          </pre>
        )}
      </div>
    )
  }

  // 6. XML or plain text
  if ((kind === 'xml' || kind === 'text') && typeof responseInfo.prettyPayload === 'string') {
    const ext = kind === 'xml' ? 'xml' : 'txt'
    const mime = kind === 'xml' ? 'application/xml;charset=utf-8' : 'text/plain;charset=utf-8'
    return (
      <div className="flex-1 min-h-0 flex flex-col gap-2 h-full">
        <div className="flex items-center justify-between gap-2 shrink-0 font-sans">
          <div className="flex items-center gap-2">
            {contentType && (
              <Badge variant="outline" className="font-mono text-[10px]">
                {contentType}
              </Badge>
            )}
            <span className="text-[10px] text-slate-400 uppercase">{kind}</span>
          </div>
          <div className="flex items-center gap-1">
            <button
              type="button"
              onClick={() => setLineWrap((w) => !w)}
              className={`p-1 rounded cursor-pointer ${
                lineWrap
                  ? 'bg-blue-50 dark:bg-blue-950/40 text-blue-600 dark:text-blue-400'
                  : 'text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800'
              }`}
              title="自动换行"
            >
              <WrapText className="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              onClick={() => void handleCopyText(responseInfo.prettyPayload)}
              className="p-1 rounded text-slate-500 hover:text-slate-800 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
              title="复制响应"
            >
              {copied ? <Check className="h-3.5 w-3.5 text-emerald-600" /> : <Copy className="h-3.5 w-3.5" />}
            </button>
            <button
              type="button"
              onClick={() => downloadTextFile(responseInfo.prettyPayload, mime, `${safeSlug}.${ext}`)}
              className="p-1 rounded text-slate-500 hover:text-slate-800 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
              title={`下载 .${ext} 文件`}
            >
              <Download className="h-3.5 w-3.5" />
            </button>
            {onClear && (
              <button
                type="button"
                onClick={onClear}
                className="p-1 rounded text-slate-500 hover:text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/30 cursor-pointer"
                title="清空响应"
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </div>
        <pre
          className={`flex-1 min-h-[160px] overflow-auto rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-3 text-xs font-mono text-slate-800 dark:text-slate-200 leading-relaxed ${
            lineWrap ? 'whitespace-pre-wrap break-all' : 'whitespace-pre'
          }`}
        >
          {responseInfo.prettyPayload}
        </pre>
      </div>
    )
  }

  // 7. Default JSON viewer with live JSONPath/keyword filter, wrap, copy, download, clear, & extract variable
  const displayedJsonText = parsedJson.isJson
    ? JSON.stringify(queryOutcome.matched ? queryOutcome.result : parsedJson.data, null, 2)
    : typeof responseInfo.prettyPayload === 'string'
    ? responseInfo.prettyPayload
    : JSON.stringify(responseInfo.prettyPayload ?? rawFallback, null, 2)

  return (
    <div className="flex-1 min-h-0 flex flex-col gap-1.5 h-full relative">
      {/* Compact response utility toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-2 shrink-0 font-sans">
        <div className="relative flex-1 min-w-[180px] max-w-md flex items-center">
          <Search className="h-3.5 w-3.5 text-slate-400 absolute left-2.5 pointer-events-none" />
          <input
            type="text"
            value={filterQuery}
            onChange={(e) => setFilterQuery(e.target.value)}
            placeholder="过滤响应：关键词 或 $.data.items[*].id"
            className="w-full h-7 pl-8 pr-16 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-[11px] font-mono text-slate-800 dark:text-slate-100 focus:outline-none focus:border-blue-500"
          />
          {filterQuery && (
            <button
              type="button"
              onClick={() => setFilterQuery('')}
              className="absolute right-2 text-slate-400 hover:text-slate-600 cursor-pointer"
              title="清除过滤"
            >
              <X className="h-3 w-3" />
            </button>
          )}
        </div>

        <div className="flex items-center gap-1">
          {queryOutcome.error && (
            <span className="text-[10px] px-1.5 py-0.5 rounded bg-amber-50 dark:bg-amber-950/40 text-amber-700 dark:text-amber-300 border border-amber-200 dark:border-amber-800">
              {queryOutcome.error}
            </span>
          )}
          {parsedJson.isJson && filterQuery.trim() && !queryOutcome.matched && !queryOutcome.error && (
            <span className="text-[10px] px-1.5 py-0.5 rounded bg-amber-50 dark:bg-amber-950/40 text-amber-700 dark:text-amber-300 border border-amber-200 dark:border-amber-800">
              无匹配结果
            </span>
          )}
          {parsedJson.isJson && onExtractVariable && (
            <button
              type="button"
              onClick={() => setShowExtract((v) => !v)}
              className={`inline-flex items-center gap-1 h-7 px-2 rounded-md border text-[11px] font-medium cursor-pointer transition-colors ${
                showExtract
                  ? 'bg-blue-600 text-white border-blue-600'
                  : 'bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300 border-slate-200 dark:border-slate-700 hover:bg-slate-50 dark:hover:bg-slate-800'
              }`}
              title="从响应 JSON 字段一键提取为业务变量"
            >
              <Braces className="h-3 w-3" />
              <span>提取变量</span>
            </button>
          )}
          <button
            type="button"
            onClick={() => setLineWrap((w) => !w)}
            className={`p-1.5 rounded-md border cursor-pointer transition-colors ${
              lineWrap
                ? 'bg-blue-50 dark:bg-blue-950/40 text-blue-600 dark:text-blue-400 border-blue-200 dark:border-blue-800'
                : 'bg-white dark:bg-slate-900 text-slate-500 border-slate-200 dark:border-slate-700 hover:bg-slate-50 dark:hover:bg-slate-800'
            }`}
            title={lineWrap ? '关闭自动换行' : '开启自动换行'}
          >
            <WrapText className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={() => void handleCopyText(displayedJsonText)}
            className="p-1.5 rounded-md border bg-white dark:bg-slate-900 text-slate-500 border-slate-200 dark:border-slate-700 hover:bg-slate-50 dark:hover:bg-slate-800 cursor-pointer"
            title="复制当前展示内容"
          >
            {copied ? <Check className="h-3.5 w-3.5 text-emerald-600" /> : <Copy className="h-3.5 w-3.5" />}
          </button>
          <button
            type="button"
            onClick={() => downloadTextFile(displayedJsonText, 'application/json;charset=utf-8', `${safeSlug}.json`)}
            className="p-1.5 rounded-md border bg-white dark:bg-slate-900 text-slate-500 border-slate-200 dark:border-slate-700 hover:bg-slate-50 dark:hover:bg-slate-800 cursor-pointer"
            title="下载为 JSON 文件"
          >
            <Download className="h-3.5 w-3.5" />
          </button>
          {onClear && (
            <button
              type="button"
              onClick={onClear}
              className="p-1.5 rounded-md border bg-white dark:bg-slate-900 text-slate-500 border-slate-200 dark:border-slate-700 hover:text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/30 cursor-pointer"
              title="清空响应"
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      </div>

      {/* Extract-to-Variable popover panel */}
      {showExtract && parsedJson.isJson && onExtractVariable && (
        <div className="rounded-lg border border-blue-200 dark:border-blue-800 bg-white dark:bg-slate-900 shadow-lg p-2.5 space-y-2 max-h-56 overflow-hidden flex flex-col shrink-0 font-sans">
          <div className="flex items-center justify-between gap-2">
            <span className="text-[11px] font-semibold text-slate-700 dark:text-slate-200">
              点击任意字段一键存为业务变量 ({filteredLeaves.length})
            </span>
            <div className="flex items-center gap-1.5">
              <input
                type="text"
                value={extractSearch}
                onChange={(e) => setExtractSearch(e.target.value)}
                placeholder="筛选路径或值..."
                className="h-6 w-36 px-2 rounded border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-850 text-[11px] font-mono focus:outline-none focus:border-blue-500"
              />
              <button
                type="button"
                onClick={() => setShowExtract(false)}
                className="text-slate-400 hover:text-slate-600 cursor-pointer"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
          <div className="overflow-y-auto divide-y divide-slate-100 dark:divide-slate-800 max-h-40">
            {filteredLeaves.map((entry) => (
              <button
                key={entry.path}
                type="button"
                onClick={() => {
                  setShowExtract(false)
                  onExtractVariable(entry.suggestedKey, entry.value, entry.path)
                }}
                className="w-full text-left flex items-center justify-between gap-3 px-2 py-1.5 text-[11px] hover:bg-blue-50/70 dark:hover:bg-blue-950/30 rounded cursor-pointer"
              >
                <span className="font-mono text-blue-600 dark:text-blue-400 truncate">
                  {entry.path}
                </span>
                <span className="font-mono text-slate-600 dark:text-slate-300 truncate max-w-[45%]">
                  {entry.value}
                </span>
              </button>
            ))}
            {filteredLeaves.length === 0 && (
              <div className="py-3 text-center text-[11px] text-slate-400">
                没有可提取的标量字段
              </div>
            )}
          </div>
        </div>
      )}

      <JsonCodeEditor
        value={displayedJsonText}
        readOnly={true}
        showLineNumbers={true}
        lineWrapping={lineWrap}
        showToolbar={false}
        className="flex-1 h-full min-h-[140px]"
        label="格式化应答 (Response Pretty)"
      />
    </div>
  )
}
