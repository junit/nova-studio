import React, { useState } from 'react'
import { Download, Eye, FileCode, FileDown } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { JsonCodeEditor } from '@/components/common/JsonCodeEditor'
import type { ClassifiedInvokeResponse } from '@/lib/workbench-protocol'

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

function downloadBase64File(base64: string, contentType: string, filename: string) {
  const binary = atob(base64)
  const len = binary.length
  const bytes = new Uint8Array(len)
  for (let i = 0; i < len; i++) {
    bytes[i] = binary.charCodeAt(i)
  }
  const blob = new Blob([bytes], { type: contentType || 'application/octet-stream' })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename || 'response.bin'
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export interface ProtocolResponseViewerProps {
  responseInfo: ClassifiedInvokeResponse
  rawFallback: any
}

export const ProtocolResponseViewer: React.FC<ProtocolResponseViewerProps> = ({
  responseInfo,
  rawFallback,
}) => {
  const [htmlViewMode, setHtmlViewMode] = useState<'source' | 'preview'>('source')
  const kind = responseInfo.responseKind
  const contentType = responseInfo.responseContentType || ''
  const base64 = responseInfo.responseBase64
  const filename = responseInfo.responseFilename || 'download.bin'
  const sizeBytes = responseInfo.responseSizeBytes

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

  // 2. Binary file download card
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

  // 3. Empty body (e.g. 204 No Content)
  if (kind === 'empty') {
    return (
      <div className="flex-1 min-h-0 flex items-center justify-center rounded-xl border border-dashed border-slate-200 dark:border-slate-800 text-xs text-slate-400 font-sans">
        服务端返回空响应体（0 B）。
      </div>
    )
  }

  // 4. HTML response (source or sandboxed iframe preview)
  if (kind === 'html' && typeof responseInfo.prettyPayload === 'string') {
    return (
      <div className="flex-1 min-h-0 flex flex-col gap-2 h-full">
        <div className="flex items-center justify-between text-xs font-sans shrink-0">
          <Badge variant="outline" className="font-mono text-[10px]">
            {contentType || 'text/html'}
          </Badge>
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
        </div>
        {htmlViewMode === 'preview' ? (
          <iframe
            title="HTML 响应沙箱预览"
            sandbox=""
            srcDoc={responseInfo.prettyPayload}
            className="flex-1 w-full min-h-[180px] rounded-xl border border-slate-200 dark:border-slate-800 bg-white"
          />
        ) : (
          <pre className="flex-1 min-h-[160px] overflow-auto rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-3 text-xs font-mono text-slate-800 dark:text-slate-200 whitespace-pre-wrap break-all">
            {responseInfo.prettyPayload}
          </pre>
        )}
      </div>
    )
  }

  // 5. XML or plain text
  if ((kind === 'xml' || kind === 'text') && typeof responseInfo.prettyPayload === 'string') {
    return (
      <div className="flex-1 min-h-0 flex flex-col gap-2 h-full">
        {contentType && (
          <div className="flex items-center gap-2 shrink-0 font-sans">
            <Badge variant="outline" className="font-mono text-[10px]">
              {contentType}
            </Badge>
            <span className="text-[10px] text-slate-400 uppercase">{kind}</span>
          </div>
        )}
        <pre className="flex-1 min-h-[160px] overflow-auto rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-3 text-xs font-mono text-slate-800 dark:text-slate-200 whitespace-pre-wrap break-all leading-relaxed">
          {responseInfo.prettyPayload}
        </pre>
      </div>
    )
  }

  // 6. Default JSON viewer
  return (
    <div className="flex-1 min-h-0 flex flex-col h-full">
      <JsonCodeEditor
        value={
          typeof responseInfo.prettyPayload === 'string'
            ? responseInfo.prettyPayload
            : JSON.stringify(responseInfo.prettyPayload ?? rawFallback, null, 2)
        }
        readOnly={true}
        showLineNumbers={true}
        className="flex-1 h-full min-h-[160px]"
        label="格式化应答 (Response Pretty)"
      />
    </div>
  )
}
