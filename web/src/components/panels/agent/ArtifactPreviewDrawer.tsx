import { useEffect, useMemo, useState } from 'react'
import { Check, Copy, Download, Eye, FileText, Loader2, X } from 'lucide-react'
import { MarkdownView } from '@/components/common/MarkdownView'
import { downloadWithAuth, fetchAuthenticatedBlob } from '@/lib/auth'
import { copyText } from '@/lib/clipboard'

export interface PreviewableArtifactFile {
  url: string
  name: string
  type?: string
  category?: string
  size_formatted?: string
}

interface ArtifactPreviewDrawerProps {
  file: PreviewableArtifactFile | null
  onClose: () => void
}

const IMAGE_EXTS = new Set(['png', 'jpg', 'jpeg', 'webp', 'gif', 'bmp', 'svg'])
const TEXT_EXTS = new Set(['txt', 'log', 'py', 'yaml', 'yml', 'xml', 'sql', 'html', 'htm', 'js', 'ts', 'tsx', 'css', 'sh', 'ini', 'toml'])
const PREVIEWABLE_EXTS = new Set([...IMAGE_EXTS, ...TEXT_EXTS, 'pdf', 'md', 'markdown', 'csv', 'tsv', 'json'])

function getExtension(name?: string, type?: string): string {
  const fromName = (name || '').includes('.') ? (name || '').split('.').pop()?.toLowerCase() || '' : ''
  return fromName || (type || '').toLowerCase()
}

export function isPreviewableArtifact(name?: string, type?: string, category?: string): boolean {
  if (category === 'image') return true
  const ext = getExtension(name, type)
  return PREVIEWABLE_EXTS.has(ext)
}

function parseDelimitedRows(text: string, delimiter: string, maxRows = 200): { rows: string[][]; truncated: boolean } {
  const rows: string[][] = []
  let row: string[] = []
  let field = ''
  let inQuotes = false
  let truncated = false

  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i]
    if (inQuotes) {
      if (ch === '"' && text[i + 1] === '"') {
        field += '"'
        i += 1
      } else if (ch === '"') {
        inQuotes = false
      } else {
        field += ch
      }
      continue
    }
    if (ch === '"') {
      inQuotes = true
    } else if (ch === delimiter) {
      row.push(field)
      field = ''
    } else if (ch === '\n' || ch === '\r') {
      if (ch === '\r' && text[i + 1] === '\n') i += 1
      row.push(field)
      field = ''
      if (row.some((cell) => cell.length > 0)) {
        rows.push(row)
        if (rows.length >= maxRows + 1) {
          truncated = true
          break
        }
      }
      row = []
    } else {
      field += ch
    }
  }
  if (!truncated && (field.length > 0 || row.length > 0)) {
    row.push(field)
    if (row.some((cell) => cell.length > 0)) rows.push(row)
  }
  return { rows, truncated }
}

export function ArtifactPreviewDrawer({ file, onClose }: ArtifactPreviewDrawerProps) {
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [textContent, setTextContent] = useState('')
  const [blobUrl, setBlobUrl] = useState<string | null>(null)
  const [copied, setCopied] = useState(false)

  const ext = getExtension(file?.name, file?.type)
  const isImage = Boolean(file && (file.category === 'image' || IMAGE_EXTS.has(ext)))
  const isPdf = Boolean(file && ext === 'pdf')
  const isMarkdown = Boolean(file && (ext === 'md' || ext === 'markdown'))
  const isTable = Boolean(file && (ext === 'csv' || ext === 'tsv'))
  const isJson = Boolean(file && ext === 'json')
  const isTextPreview = Boolean(file && !isImage && !isPdf)

  useEffect(() => {
    if (!file) return
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', handleKey)
    return () => document.removeEventListener('keydown', handleKey)
  }, [file, onClose])

  useEffect(() => {
    if (!file) {
      setTextContent('')
      setError(null)
      setLoading(false)
      setBlobUrl(null)
      return
    }
    let cancelled = false
    let createdUrl: string | null = null
    setLoading(true)
    setError(null)
    setTextContent('')
    setBlobUrl(null)

    fetchAuthenticatedBlob(file.url, 20 * 1024 * 1024)
      .then(async (blob) => {
        if (cancelled) return
        if (isImage || isPdf) {
          createdUrl = URL.createObjectURL(blob)
          setBlobUrl(createdUrl)
        } else {
          const raw = await blob.text()
          if (cancelled) return
          if (isJson) {
            try {
              setTextContent(JSON.stringify(JSON.parse(raw), null, 2))
            } catch {
              setTextContent(raw)
            }
          } else {
            setTextContent(raw)
          }
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : '加载预览内容失败')
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })

    return () => {
      cancelled = true
      if (createdUrl) {
        URL.revokeObjectURL(createdUrl)
      }
    }
  }, [file, isImage, isPdf, isJson])

  const parsedTable = useMemo(() => {
    if (!isTable || !textContent) return null
    return parseDelimitedRows(textContent, ext === 'tsv' ? '\t' : ',', 200)
  }, [isTable, textContent, ext])

  if (!file) {
    return null
  }

  const handleCopy = async () => {
    const ok = await copyText(textContent)
    if (ok) {
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    }
  }

  const headerRow = parsedTable?.rows[0] || []
  const bodyRows = parsedTable ? parsedTable.rows.slice(1) : []

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-slate-950/40 backdrop-blur-[1px]" onClick={onClose}>
      <aside
        role="dialog"
        aria-label={`预览文件 ${file.name}`}
        onClick={(event) => event.stopPropagation()}
        className="h-full w-full max-w-3xl bg-white dark:bg-slate-900 border-l border-slate-200 dark:border-slate-800 shadow-2xl flex flex-col"
      >
        <div className="px-4 py-3 border-b border-slate-200 dark:border-slate-800 bg-slate-50/80 dark:bg-slate-950/70 flex items-center justify-between gap-3 shrink-0">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="w-8 h-8 rounded-lg bg-blue-50 dark:bg-blue-950/60 border border-blue-200/70 dark:border-blue-800 flex items-center justify-center shrink-0">
              <FileText className="h-4 w-4 text-blue-600 dark:text-blue-400" />
            </div>
            <div className="min-w-0">
              <div className="text-xs font-semibold text-slate-900 dark:text-slate-100 truncate" title={file.name}>
                {file.name}
              </div>
              <div className="text-[10px] font-mono text-slate-500 flex items-center gap-1.5">
                <span>{(ext || file.type || 'FILE').toUpperCase()}</span>
                {file.size_formatted && (
                  <>
                    <span>·</span>
                    <span>{file.size_formatted}</span>
                  </>
                )}
              </div>
            </div>
          </div>

          <div className="flex items-center gap-1.5 shrink-0">
            {isTextPreview && textContent && (
              <button
                type="button"
                onClick={() => void handleCopy()}
                className="h-7 px-2.5 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-[11px] font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 inline-flex items-center gap-1 cursor-pointer"
              >
                {copied ? <Check className="h-3.5 w-3.5 text-emerald-600" /> : <Copy className="h-3.5 w-3.5" />}
                <span>{copied ? '已复制' : '复制'}</span>
              </button>
            )}
            <button
              type="button"
              onClick={() => {
                const dlUrl = file.url.includes('?') ? `${file.url}&download=true` : `${file.url}?download=true`
                void downloadWithAuth(dlUrl, file.name)
              }}
              className="h-7 px-2.5 rounded-lg bg-blue-600 hover:bg-blue-500 text-white text-[11px] font-medium inline-flex items-center gap-1 cursor-pointer"
            >
              <Download className="h-3.5 w-3.5" />
              <span>下载</span>
            </button>
            <button
              type="button"
              onClick={onClose}
              aria-label="关闭预览"
              className="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        <div className="flex-1 min-h-0 overflow-auto bg-white dark:bg-slate-900">
          {loading ? (
            <div className="h-full flex items-center justify-center gap-2 text-xs text-slate-500">
              <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
              <span>正在加载在线预览…</span>
            </div>
          ) : error ? (
            <div className="h-full flex flex-col items-center justify-center gap-2 p-6 text-center text-xs text-rose-600 dark:text-rose-400">
              <Eye className="h-6 w-6 opacity-50" />
              <span>{error}</span>
            </div>
          ) : isPdf && blobUrl ? (
            <iframe src={blobUrl} title={file.name} className="w-full h-full border-0" />
          ) : isImage && blobUrl ? (
            <div className="h-full flex items-center justify-center p-6 bg-slate-50 dark:bg-slate-950">
              <img src={blobUrl} alt={file.name} className="max-w-full max-h-full object-contain rounded-lg shadow-sm" />
            </div>
          ) : isMarkdown ? (
            <div className="p-5 text-xs">
              <MarkdownView content={textContent} copyable={false} />
            </div>
          ) : isTable && parsedTable ? (
            <div className="flex flex-col h-full">
              <div className="px-4 py-2 border-b border-slate-100 dark:border-slate-800 text-[11px] text-slate-500 flex items-center justify-between shrink-0">
                <span>共展示 {bodyRows.length} 行 × {headerRow.length} 列</span>
                {parsedTable.truncated && <span className="text-amber-600 dark:text-amber-400">已截断前 200 行，完整内容请下载查看</span>}
              </div>
              <div className="flex-1 overflow-auto">
                <table className="w-full border-collapse text-[11px] font-mono">
                  <thead className="sticky top-0 bg-slate-100 dark:bg-slate-800 text-slate-700 dark:text-slate-200">
                    <tr>
                      <th className="px-2.5 py-2 border-b border-r border-slate-200 dark:border-slate-700 text-left text-slate-400 w-10">#</th>
                      {headerRow.map((cell, idx) => (
                        <th key={idx} className="px-2.5 py-2 border-b border-r border-slate-200 dark:border-slate-700 text-left whitespace-nowrap font-semibold">
                          {cell}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {bodyRows.map((row, rIdx) => (
                      <tr key={rIdx} className="odd:bg-white even:bg-slate-50/50 dark:odd:bg-slate-900 dark:even:bg-slate-950/40 hover:bg-blue-50/40 dark:hover:bg-blue-950/20">
                        <td className="px-2.5 py-1.5 border-b border-r border-slate-100 dark:border-slate-800 text-slate-400">{rIdx + 1}</td>
                        {headerRow.map((_, cIdx) => (
                          <td key={cIdx} className="px-2.5 py-1.5 border-b border-r border-slate-100 dark:border-slate-800 whitespace-nowrap max-w-[320px] truncate text-slate-700 dark:text-slate-200" title={row[cIdx] || ''}>
                            {row[cIdx] || ''}
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          ) : (
            <pre className="p-4 text-[11px] font-mono leading-relaxed text-slate-800 dark:text-slate-200 whitespace-pre-wrap break-words select-text">
              {textContent}
            </pre>
          )}
        </div>
      </aside>
    </div>
  )
}
