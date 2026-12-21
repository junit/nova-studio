import React, { useMemo, useState } from 'react'
import { AlertCircle, Terminal, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { parseCurlCommand, type ParsedCurlRequest } from '@/lib/curl-parser'

export interface ImportCurlModalProps {
  open: boolean
  onClose: () => void
  onImport: (parsed: ParsedCurlRequest) => void
}

export const ImportCurlModal: React.FC<ImportCurlModalProps> = ({
  open,
  onClose,
  onImport,
}) => {
  const [rawCurl, setRawCurl] = useState('')

  const preview = useMemo<{ parsed?: ParsedCurlRequest; error?: string }>(() => {
    if (!rawCurl.trim()) return {}
    try {
      return { parsed: parseCurlCommand(rawCurl) }
    } catch (e: any) {
      return { error: e?.message || '解析失败' }
    }
  }, [rawCurl])

  if (!open) return null

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 backdrop-blur-[1px] p-4">
      <div className="w-full max-w-2xl rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-2xl overflow-hidden flex flex-col">
        <div className="flex items-center justify-between px-4 py-3 border-b border-slate-200 dark:border-slate-800">
          <div className="flex items-center gap-2">
            <Terminal className="h-4 w-4 text-blue-600 dark:text-blue-400" />
            <h3 className="text-sm font-bold text-slate-800 dark:text-slate-100">
              导入 cURL 命令
            </h3>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="p-4 space-y-3">
          <p className="text-xs text-slate-500 dark:text-slate-400">
            粘贴从浏览器 DevTools、接口文档或终端复制的 <code className="font-mono">curl</code> 命令，自动解析 Query、Headers、Cookies、鉴权与请求体并回填到当前标签页。
          </p>
          <textarea
            rows={7}
            value={rawCurl}
            onChange={(e) => setRawCurl(e.target.value)}
            placeholder={`curl -X POST "https://api.example.com/v1/orders?dry=1" \\\n  -H "Content-Type: application/json" \\\n  -H "X-Trace-Id: abc123" \\\n  -d '{"sku":"PRO","qty":2}'`}
            autoFocus
            className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50/70 dark:bg-slate-950 p-3 text-xs font-mono text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/20 focus:border-blue-500"
          />

          {preview.error && (
            <div className="flex items-center gap-1.5 text-xs text-rose-600 dark:text-rose-400 bg-rose-50 dark:bg-rose-950/30 border border-rose-200 dark:border-rose-800 rounded-lg px-3 py-2">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" />
              <span>{preview.error}</span>
            </div>
          )}

          {preview.parsed && (
            <div className="rounded-lg border border-emerald-200 dark:border-emerald-800/60 bg-emerald-50/60 dark:bg-emerald-950/20 px-3 py-2 text-xs text-emerald-800 dark:text-emerald-300 space-y-1">
              <div className="font-mono font-semibold truncate">
                {preview.parsed.method} {preview.parsed.url}
              </div>
              <div className="text-[11px] opacity-90">
                解析到：{preview.parsed.queryParams.length} Query · {preview.parsed.headers.length} Headers · {preview.parsed.cookies.length} Cookies · Body: {preview.parsed.bodyMode}
              </div>
              {preview.parsed.warnings.map((w, i) => (
                <div key={i} className="text-[11px] text-amber-700 dark:text-amber-300">
                  提示：{w}
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="flex items-center justify-end gap-2 px-4 py-3 border-t border-slate-200 dark:border-slate-800 bg-slate-50/50 dark:bg-slate-900">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={onClose}
            className="h-8 text-xs cursor-pointer"
          >
            取消
          </Button>
          <Button
            type="button"
            size="sm"
            disabled={!preview.parsed}
            onClick={() => {
              if (preview.parsed) {
                onImport(preview.parsed)
                setRawCurl('')
                onClose()
              }
            }}
            className="h-8 px-4 text-xs bg-blue-600 hover:bg-blue-700 text-white cursor-pointer"
          >
            导入并填充
          </Button>
        </div>
      </div>
    </div>
  )
}
