import React, { useEffect, useRef, useState } from 'react'
import {
  Eye,
  FileText,
  FolderUp,
  Globe,
  HelpCircle,
  Loader2,
  Trash2,
  Upload,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { MarkdownEditor } from '@/components/common/MarkdownEditor'
import { parseTagsInput, type SharedKbItem } from './types'

export type KbSourceTab = 'upload' | 'url' | 'manual' | 'faq'

interface KbAddSourceModalProps {
  open: boolean
  kb: SharedKbItem
  apiBase?: string
  initialTab?: KbSourceTab
  onClose: () => void
  onAdded: () => Promise<void>
  showToast: (toast: { type: 'success' | 'error' | 'info'; message: string }, duration?: number) => void
}

function parseBulkFaq(
  raw: string,
): Array<{
  question: string
  answer: string
  similar_questions: string[]
  negative_questions: string[]
}> {
  const trimmed = raw.trim()
  if (!trimmed) return []
  if (trimmed.startsWith('[')) {
    const parsed = JSON.parse(trimmed)
    if (!Array.isArray(parsed)) throw new Error('JSON 必须是数组格式')
    return parsed
      .map((item: any) => ({
        question: String(item?.question || '').trim(),
        answer: String(item?.answer || '').trim(),
        similar_questions: Array.isArray(item?.similar_questions)
          ? item.similar_questions.map((s: any) => String(s).trim()).filter(Boolean)
          : [],
        negative_questions: Array.isArray(item?.negative_questions)
          ? item.negative_questions.map((s: any) => String(s).trim()).filter(Boolean)
          : [],
      }))
      .filter((item) => item.question && item.answer)
  }
  const rows: Array<{
    question: string
    answer: string
    similar_questions: string[]
    negative_questions: string[]
  }> = []
  for (const line of trimmed.split(/\r?\n/)) {
    const t = line.trim()
    if (!t) continue
    let q = ''
    let a = ''
    if (t.includes('\t')) {
      const parts = t.split('\t')
      q = parts[0].trim()
      a = parts.slice(1).join('\t').trim()
    } else if (t.includes('::')) {
      const idx = t.indexOf('::')
      q = t.slice(0, idx).trim()
      a = t.slice(idx + 2).trim()
    } else if (t.includes('|')) {
      const idx = t.indexOf('|')
      q = t.slice(0, idx).trim()
      a = t.slice(idx + 1).trim()
    } else {
      throw new Error(`无法解析行「${t.slice(0, 30)}」，请使用「问题 | 答案」（或 Tab / :: 分隔），或粘贴 JSON 数组`)
    }
    if (q && a) {
      rows.push({ question: q, answer: a, similar_questions: [], negative_questions: [] })
    }
  }
  return rows
}

interface QueuedUploadFile {
  file: File
  relativePath: string
}

const SUPPORTED_EXTS = new Set([
  '.md',
  '.txt',
  '.pdf',
  '.docx',
  '.xlsx',
  '.pptx',
  '.html',
  '.htm',
  '.png',
  '.jpg',
  '.jpeg',
  '.webp',
  '.json',
  '.csv',
])
const IGNORED_NAMES = new Set(['.ds_store', 'thumbs.db', 'desktop.ini'])
const IGNORED_DIRS = new Set(['__macosx', '.git', 'node_modules', '.svn', '.hg'])

function shouldSkipRelativePath(relPath: string, fileName: string): boolean {
  const lowerName = (fileName || '').toLowerCase()
  if (IGNORED_NAMES.has(lowerName) || lowerName.startsWith('.')) return true
  const segments = (relPath || '').replace(/\\/g, '/').split('/').filter(Boolean)
  for (let i = 0; i < Math.max(0, segments.length - 1); i += 1) {
    const seg = segments[i].toLowerCase()
    if (IGNORED_DIRS.has(seg) || seg.startsWith('.')) return true
  }
  const dot = lowerName.lastIndexOf('.')
  const ext = dot >= 0 ? lowerName.slice(dot) : ''
  return !SUPPORTED_EXTS.has(ext)
}

async function readDroppedEntries(dataTransfer: DataTransfer): Promise<QueuedUploadFile[]> {
  const items = Array.from(dataTransfer.items || [])
  const entries = items
    .map((item) => (item as any).webkitGetAsEntry?.())
    .filter(Boolean)
  if (entries.length === 0) {
    return Array.from(dataTransfer.files || []).map((file) => ({
      file,
      relativePath: (file as any).webkitRelativePath || file.name,
    }))
  }
  const collected: QueuedUploadFile[] = []
  const walk = async (entry: any, prefix: string): Promise<void> => {
    if (entry.isFile) {
      await new Promise<void>((resolve) => {
        entry.file(
          (file: File) => {
            const rel = prefix ? `${prefix}/${file.name}` : file.name
            collected.push({ file, relativePath: rel })
            resolve()
          },
          () => resolve(),
        )
      })
    } else if (entry.isDirectory) {
      const dirName = String(entry.name || '')
      if (IGNORED_DIRS.has(dirName.toLowerCase()) || dirName.startsWith('.')) return
      const reader = entry.createReader()
      const nextPrefix = prefix ? `${prefix}/${dirName}` : dirName
      await new Promise<void>((resolve) => {
        const readBatch = () => {
          reader.readEntries(
            async (batch: any[]) => {
              if (!batch || batch.length === 0) {
                resolve()
                return
              }
              for (const child of batch) {
                await walk(child, nextPrefix)
              }
              readBatch()
            },
            () => resolve(),
          )
        }
        readBatch()
      })
    }
  }
  for (const entry of entries) {
    await walk(entry, '')
  }
  return collected
}

export const KbAddSourceModal: React.FC<KbAddSourceModalProps> = ({
  open,
  kb,
  apiBase,
  initialTab,
  onClose,
  onAdded,
  showToast,
}) => {
  const resolvedApiBase = apiBase || `/api/agent/knowledge-bases/${encodeURIComponent(kb.kb_id)}`
  const [tab, setTab] = useState<KbSourceTab>('upload')
  const [submitting, setSubmitting] = useState(false)

  // Multi-file & folder upload state
  const [files, setFiles] = useState<QueuedUploadFile[]>([])
  const [skippedCount, setSkippedCount] = useState(0)
  const [isDragging, setIsDragging] = useState(false)
  const [uploadStatus, setUploadStatus] = useState('')
  const fileInputRef = useRef<HTMLInputElement>(null)
  const folderInputRef = useRef<HTMLInputElement>(null)

  // URL import state
  const [urlValue, setUrlValue] = useState('')
  const [urlTitle, setUrlTitle] = useState('')
  const [urlTags, setUrlTags] = useState('')

  // Manual Markdown state
  const [manualTitle, setManualTitle] = useState('')
  const [manualTags, setManualTags] = useState('')
  const [manualContent, setManualContent] = useState('# 标题\n\n在这里编写文档正文。\n')

  // FAQ state
  const [faqMode, setFaqMode] = useState<'single' | 'bulk'>('single')
  const [faqQuestion, setFaqQuestion] = useState('')
  const [faqSimilar, setFaqSimilar] = useState('')
  const [faqNegative, setFaqNegative] = useState('')
  const [faqAnswer, setFaqAnswer] = useState('')
  const [faqBulkText, setFaqBulkText] = useState('')

  // Chunker preview state
  const [previewLoading, setPreviewLoading] = useState(false)
  const [chunkPreview, setChunkPreview] = useState<{
    total_chunks: number
    avg_chars: number
    max_chars: number
    truncated: boolean
    chunks: Array<{
      index: number
      title: string
      content: string
      char_count: number
      token_count: number
      has_code_block: boolean
      has_table: boolean
    }>
  } | null>(null)

  useEffect(() => {
    if (!open) return
    setTab(initialTab || (kb.kb_type === 'faq' ? 'faq' : 'upload'))
    setSubmitting(false)
    setFiles([])
    setSkippedCount(0)
    setIsDragging(false)
    setUploadStatus('')
    setUrlValue('')
    setUrlTitle('')
    setUrlTags('')
    setManualTitle('')
    setManualTags('')
    setManualContent('# 标题\n\n在这里编写文档正文。\n')
    setFaqMode('single')
    setFaqQuestion('')
    setFaqSimilar('')
    setFaqNegative('')
    setFaqAnswer('')
    setFaqBulkText('')
    setChunkPreview(null)
    setPreviewLoading(false)
  }, [open, kb.kb_id, kb.kb_type, initialTab])

  useEffect(() => {
    setChunkPreview(null)
  }, [tab])

  useEffect(() => {
    if (!open) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !submitting) {
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [open, submitting, onClose])

  if (!open) return null

  const appendQueuedFiles = (incoming: QueuedUploadFile[]) => {
    if (!incoming.length) return
    let skipped = 0
    const accepted: QueuedUploadFile[] = []
    for (const item of incoming) {
      const rel = item.relativePath || (item.file as any).webkitRelativePath || item.file.name
      if (shouldSkipRelativePath(rel, item.file.name)) {
        skipped += 1
        continue
      }
      accepted.push({ file: item.file, relativePath: rel })
    }
    if (skipped > 0) setSkippedCount((prev) => prev + skipped)
    if (!accepted.length) {
      if (skipped > 0) {
        showToast({ type: 'info', message: `已忽略 ${skipped} 个隐藏文件或不支持的格式` })
      }
      return
    }
    setFiles((prev) => {
      const seen = new Set(prev.map((p) => `${p.relativePath}:${p.file.size}:${p.file.lastModified}`))
      const next = [...prev]
      for (const item of accepted) {
        const key = `${item.relativePath}:${item.file.size}:${item.file.lastModified}`
        if (!seen.has(key)) {
          seen.add(key)
          next.push(item)
        }
      }
      return next
    })
  }

  const appendFiles = (list: FileList | File[]) => {
    const incoming = Array.from(list || []).map((file) => ({
      file,
      relativePath: (file as any).webkitRelativePath || file.name,
    }))
    appendQueuedFiles(incoming)
  }

  const handleUploadFiles = async () => {
    if (!files.length || submitting) return
    setSubmitting(true)
    let successCount = 0
    const failures: string[] = []
    const failedFiles: QueuedUploadFile[] = []
    try {
      for (let i = 0; i < files.length; i++) {
        const item = files[i]
        const f = item.file
        const rel = item.relativePath || f.name
        setUploadStatus(`正在上传 (${i + 1}/${files.length})：${rel}`)
        try {
          const form = new FormData()
          form.append('file', f)
          if (rel.includes('/')) {
            form.append('relative_path', rel)
          }
          const res = await fetch(
            `${resolvedApiBase}/upload`,
            { method: 'POST', body: form },
          )
          const data = await res.json().catch(() => ({}))
          if (!res.ok) {
            throw new Error(typeof data?.detail === 'string' ? data.detail : `HTTP ${res.status}`)
          }
          successCount += 1
        } catch (err: any) {
          failures.push(`${rel}: ${String(err?.message || err)}`)
          failedFiles.push(item)
        }
      }
      if (successCount > 0) {
        await onAdded()
      }
      if (failures.length === 0) {
        showToast({ type: 'success', message: `已成功上传 ${successCount} 份文档` })
        onClose()
      } else {
        setFiles(failedFiles)
        showToast({
          type: successCount > 0 ? 'info' : 'error',
          message: `成功 ${successCount} 份，失败 ${failures.length} 份（已保留失败文件便于重试）：${failures[0]}`,
        })
      }
    } finally {
      setUploadStatus('')
      setSubmitting(false)
    }
  }

  const handleImportUrl = async () => {
    const cleanUrl = urlValue.trim()
    if (!cleanUrl || submitting) return
    setSubmitting(true)
    try {
      const res = await fetch(
        `${resolvedApiBase}/docs/url`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            url: cleanUrl,
            title: urlTitle.trim(),
            tags: parseTagsInput(urlTags).length ? parseTagsInput(urlTags) : undefined,
          }),
        },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '网页导入失败')
      }
      await onAdded()
      showToast({ type: 'success', message: `已导入网页《${data?.doc?.name || cleanUrl}》` })
      onClose()
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setSubmitting(false)
    }
  }

  const handlePreviewManualChunks = async () => {
    if (!manualContent.trim() || previewLoading) return
    setPreviewLoading(true)
    try {
      const res = await fetch('/api/agent/knowledge/chunker/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          content: manualContent,
          filename: `${manualTitle.trim() || 'preview'}.md`,
          chunk_size: kb.chunk_size || 650,
          chunk_overlap_lines: typeof kb.chunk_overlap_lines === 'number' ? kb.chunk_overlap_lines : 2,
          kb_type: kb.kb_type || 'document',
        }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '预览切片失败')
      }
      setChunkPreview({
        total_chunks: Number(data?.total_chunks || 0),
        avg_chars: Number(data?.avg_chars || 0),
        max_chars: Number(data?.max_chars || 0),
        truncated: Boolean(data?.truncated),
        chunks: Array.isArray(data?.chunks) ? data.chunks : [],
      })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setPreviewLoading(false)
    }
  }

  const handleCreateManual = async () => {
    if (!manualTitle.trim() || !manualContent.trim() || submitting) return
    setSubmitting(true)
    try {
      const res = await fetch(
        `${resolvedApiBase}/docs/manual`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            title: manualTitle.trim(),
            content: manualContent,
            tags: parseTagsInput(manualTags).length ? parseTagsInput(manualTags) : undefined,
          }),
        },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '创建文档失败')
      }
      await onAdded()
      showToast({ type: 'success', message: `已创建文档《${manualTitle.trim()}》` })
      onClose()
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setSubmitting(false)
    }
  }

  const handleSaveFaq = async () => {
    if (submitting) return
    let payload: Record<string, any>
    if (faqMode === 'single') {
      if (!faqQuestion.trim() || !faqAnswer.trim()) {
        showToast({ type: 'error', message: '请填写标准问题和标准答案' })
        return
      }
      payload = {
        question: faqQuestion.trim(),
        answer: faqAnswer.trim(),
        similar_questions: faqSimilar
          .split(/\r?\n/)
          .map((s) => s.trim())
          .filter(Boolean),
        negative_questions: faqNegative
          .split(/\r?\n/)
          .map((s) => s.trim())
          .filter(Boolean),
      }
    } else {
      let entries: Array<{
        question: string
        answer: string
        similar_questions: string[]
        negative_questions: string[]
      }>
      try {
        entries = parseBulkFaq(faqBulkText)
      } catch (err: any) {
        showToast({ type: 'error', message: String(err?.message || err) })
        return
      }
      if (!entries.length) {
        showToast({ type: 'error', message: '未解析到有效的 FAQ 条目' })
        return
      }
      payload = { entries }
    }

    setSubmitting(true)
    try {
      const res = await fetch(
        `${resolvedApiBase}/docs/faq`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '导入 FAQ 失败')
      }
      await onAdded()
      showToast({ type: 'success', message: `已录入 ${data?.count || 1} 条 FAQ 问答` })
      onClose()
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setSubmitting(false)
    }
  }

  const canConfirm =
    tab === 'upload'
      ? files.length > 0
      : tab === 'url'
      ? urlValue.trim().length > 0
      : tab === 'manual'
      ? manualTitle.trim().length > 0 && manualContent.trim().length > 0
      : faqMode === 'single'
      ? faqQuestion.trim().length > 0 && faqAnswer.trim().length > 0
      : faqBulkText.trim().length > 0

  const handleConfirm = () => {
    if (tab === 'upload') void handleUploadFiles()
    else if (tab === 'url') void handleImportUrl()
    else if (tab === 'manual') void handleCreateManual()
    else void handleSaveFaq()
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={`添加资料 · ${kb.name}`}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !submitting) onClose()
      }}
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-xs"
    >
      <div className="flex max-h-[88vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900">
        <header className="flex shrink-0 items-center justify-between border-b border-slate-200 px-5 py-3.5 dark:border-slate-800">
          <div>
            <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">
              添加资料 · {kb.name}
            </h3>
            <p className="text-[11px] text-slate-500 dark:text-slate-400">
              支持批量上传文档、安全抓取网页 URL、在线编写 Markdown 或录入 FAQ 问答
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-600 dark:hover:bg-slate-800 cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </header>

        <div className="flex shrink-0 flex-wrap gap-1 border-b border-slate-200 bg-slate-50/70 px-5 py-2 text-xs dark:border-slate-800 dark:bg-slate-950/50">
          {([
            ['upload', '多文件上传', Upload],
            ['url', '网页 URL 导入', Globe],
            ['manual', '在线写 Markdown', FileText],
            ['faq', '录入 FAQ', HelpCircle],
          ] as const).map(([key, label, Icon]) => (
            <button
              key={key}
              type="button"
              disabled={submitting}
              onClick={() => setTab(key)}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium transition-colors cursor-pointer disabled:opacity-50 ${
                tab === key
                  ? 'bg-white text-sky-600 shadow-2xs dark:bg-slate-800 dark:text-sky-400'
                  : 'text-slate-500 hover:text-slate-800 dark:hover:text-slate-200'
              }`}
            >
              <Icon className="h-3.5 w-3.5" />
              <span>{label}</span>
            </button>
          ))}
        </div>

        <div className="flex-1 overflow-y-auto p-5 text-xs">
          {tab === 'upload' && (
            <div className="space-y-3">
              <div
                onDragOver={(e) => {
                  e.preventDefault()
                  setIsDragging(true)
                }}
                onDragLeave={() => setIsDragging(false)}
                onDrop={(e) => {
                  e.preventDefault()
                  setIsDragging(false)
                  void readDroppedEntries(e.dataTransfer).then((items) => appendQueuedFiles(items))
                }}
                onClick={() => !submitting && fileInputRef.current?.click()}
                className={`flex min-h-[168px] flex-col items-center justify-center gap-2.5 rounded-2xl border-2 border-dashed p-6 text-center transition-colors cursor-pointer ${
                  isDragging
                    ? 'border-sky-500 bg-sky-50/50 text-sky-700 dark:bg-sky-950/30 dark:text-sky-300'
                    : 'border-slate-200 bg-slate-50/60 text-slate-500 hover:border-sky-400 hover:text-sky-600 dark:border-slate-700 dark:bg-slate-950/40'
                }`}
              >
                <Upload className="h-6 w-6 text-slate-400" />
                <span className="text-sm font-semibold">点击或拖拽文件 / 文件夹到此处</span>
                <span className="text-[11px] text-slate-400">
                  上传文件夹时自动保留原有层级目录（支持 Markdown / TXT / PDF / DOCX / XLSX / PPTX / HTML / 图片 / JSON / CSV，单文件最大 20 MiB）
                </span>
                <div className="mt-1 flex flex-wrap items-center justify-center gap-2">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={submitting}
                    onClick={(e) => {
                      e.stopPropagation()
                      fileInputRef.current?.click()
                    }}
                    className="h-7 gap-1.5 bg-white text-[11px] dark:bg-slate-900 cursor-pointer"
                  >
                    <Upload className="h-3 w-3" />
                    <span>选择文件</span>
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={submitting}
                    onClick={(e) => {
                      e.stopPropagation()
                      folderInputRef.current?.click()
                    }}
                    className="h-7 gap-1.5 bg-white text-[11px] dark:bg-slate-900 cursor-pointer"
                  >
                    <FolderUp className="h-3 w-3" />
                    <span>选择文件夹</span>
                  </Button>
                </div>
                <input
                  ref={fileInputRef}
                  type="file"
                  multiple
                  accept=".md,.txt,.pdf,.docx,.xlsx,.pptx,.html,.htm,.png,.jpg,.jpeg,.webp,.json,.csv"
                  className="hidden"
                  onChange={(e) => {
                    if (e.target.files) appendFiles(e.target.files)
                    e.target.value = ''
                  }}
                />
                <input
                  ref={folderInputRef}
                  type="file"
                  multiple
                  {...({ webkitdirectory: '', directory: '' } as any)}
                  className="hidden"
                  onChange={(e) => {
                    if (e.target.files) appendFiles(e.target.files)
                    e.target.value = ''
                  }}
                />
              </div>

              {skippedCount > 0 && (
                <p className="text-[11px] text-amber-600 dark:text-amber-400">
                  已自动跳过 {skippedCount} 个隐藏文件、系统文件（如 .DS_Store）或不支持的格式。
                </p>
              )}

              {files.length > 0 && (
                <div className="space-y-1.5 rounded-xl border border-slate-200 bg-slate-50/50 p-3 dark:border-slate-800 dark:bg-slate-950/40">
                  <div className="flex items-center justify-between text-[11px] font-medium text-slate-600 dark:text-slate-300">
                    <span>待上传 ({files.length} 个文件)</span>
                    <button
                      type="button"
                      disabled={submitting}
                      onClick={() => {
                        setFiles([])
                        setSkippedCount(0)
                      }}
                      className="text-slate-400 hover:text-rose-500 cursor-pointer"
                    >
                      清空列表
                    </button>
                  </div>
                  <div className="max-h-40 divide-y divide-slate-200/70 overflow-y-auto dark:divide-slate-800">
                    {files.map((item, idx) => (
                      <div key={`${item.relativePath}-${item.file.size}-${idx}`} className="flex items-center justify-between gap-2 py-1.5">
                        <span className="truncate font-medium text-slate-700 dark:text-slate-200" title={item.relativePath}>
                          {item.relativePath}
                        </span>
                        <div className="flex shrink-0 items-center gap-2 text-[10px] text-slate-400">
                          <span>{(item.file.size / 1024).toFixed(1)} KB</span>
                          <button
                            type="button"
                            disabled={submitting}
                            onClick={() => setFiles((prev) => prev.filter((_, i) => i !== idx))}
                            className="hover:text-rose-500 cursor-pointer"
                          >
                            <Trash2 className="h-3 w-3" />
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {uploadStatus && (
                <p className="flex items-center gap-1.5 text-[11px] text-sky-600 dark:text-sky-400">
                  <Loader2 className="h-3 w-3 animate-spin" />
                  <span>{uploadStatus}</span>
                </p>
              )}
            </div>
          )}

          {tab === 'url' && (
            <div className="space-y-3">
              <label className="block space-y-1">
                <span className="font-medium text-slate-700 dark:text-slate-300">网页地址 (URL)</span>
                <input
                  value={urlValue}
                  onChange={(e) => setUrlValue(e.target.value)}
                  placeholder="https://docs.example.com/guide"
                  className="h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                />
              </label>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <label className="space-y-1">
                  <span className="font-medium text-slate-700 dark:text-slate-300">自定义标题（可选）</span>
                  <input
                    value={urlTitle}
                    onChange={(e) => setUrlTitle(e.target.value)}
                    placeholder="留空则自动读取网页标题"
                    className="h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                  />
                </label>
                <label className="space-y-1">
                  <span className="font-medium text-slate-700 dark:text-slate-300">标签（可选，逗号分隔）</span>
                  <input
                    value={urlTags}
                    onChange={(e) => setUrlTags(e.target.value)}
                    placeholder="网页导入, 官方文档"
                    className="h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                  />
                </label>
              </div>
              <p className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-[11px] text-slate-500 dark:border-slate-800 dark:bg-slate-950/50 dark:text-slate-400">
                抓取将复用系统「网络访问 → 网页读取策略」并自动阻断私网/SSRF 地址，正文由内置 webxtract 抽取器转换为干净 Markdown 后入库切片。
              </p>
            </div>
          )}

          {tab === 'manual' && (
            <div className="space-y-3">
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <label className="space-y-1">
                  <span className="font-medium text-slate-700 dark:text-slate-300">文档标题</span>
                  <input
                    value={manualTitle}
                    onChange={(e) => setManualTitle(e.target.value)}
                    placeholder="例如：线上数据库故障应急流程"
                    className="h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                  />
                </label>
                <label className="space-y-1">
                  <span className="font-medium text-slate-700 dark:text-slate-300">标签（可选，逗号分隔）</span>
                  <input
                    value={manualTags}
                    onChange={(e) => setManualTags(e.target.value)}
                    placeholder="SOP, 应急"
                    className="h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                  />
                </label>
              </div>
              <MarkdownEditor
                value={manualContent}
                onChange={setManualContent}
                disabled={submitting}
                label="Markdown 文档正文"
              />
              <div className="flex flex-wrap items-center justify-between gap-2">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={previewLoading || !manualContent.trim()}
                  onClick={() => void handlePreviewManualChunks()}
                  className="h-7 gap-1 text-[11px] cursor-pointer"
                >
                  {previewLoading ? <Loader2 className="h-3 w-3 animate-spin" /> : <Eye className="h-3 w-3" />}
                  <span>预览切片</span>
                </Button>
                {chunkPreview && (
                  <span className="font-mono text-[11px] text-slate-500 tabular-nums">
                    共 {chunkPreview.total_chunks} 块 · 平均 {chunkPreview.avg_chars} 字 · 最长 {chunkPreview.max_chars} 字
                    {chunkPreview.truncated ? '（仅展示前 100 块）' : ''}
                  </span>
                )}
              </div>
              {chunkPreview && (
                <div className="max-h-56 space-y-2 overflow-y-auto rounded-xl border border-slate-200 bg-slate-50/70 p-2.5 dark:border-slate-800 dark:bg-slate-950/60">
                  {chunkPreview.chunks.length === 0 ? (
                    <div className="py-4 text-center text-[11px] text-slate-400">未切出有效内容块</div>
                  ) : (
                    chunkPreview.chunks.map((chk) => (
                      <div
                        key={chk.index}
                        className="rounded-lg border border-slate-200/80 bg-white p-2 text-[11px] dark:border-slate-800 dark:bg-slate-900"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-1.5 pb-1">
                          <div className="flex min-w-0 items-center gap-1.5">
                            <span className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                              #{chk.index + 1}
                            </span>
                            <span className="truncate font-semibold text-slate-800 dark:text-slate-100">
                              {chk.title || '无标题'}
                            </span>
                            {chk.has_code_block && (
                              <span className="rounded bg-sky-50 px-1 py-0.5 text-[9px] text-sky-700 dark:bg-sky-950/50 dark:text-sky-300">
                                代码
                              </span>
                            )}
                            {chk.has_table && (
                              <span className="rounded bg-amber-50 px-1 py-0.5 text-[9px] text-amber-700 dark:bg-amber-950/50 dark:text-amber-300">
                                表格
                              </span>
                            )}
                          </div>
                          <span className="shrink-0 font-mono text-[10px] text-slate-400 tabular-nums">
                            {chk.char_count} 字 · {chk.token_count} tok
                          </span>
                        </div>
                        <p className="line-clamp-3 whitespace-pre-wrap break-words text-[10px] leading-relaxed text-slate-600 dark:text-slate-300">
                          {chk.content}
                        </p>
                      </div>
                    ))
                  )}
                </div>
              )}
            </div>
          )}

          {tab === 'faq' && (
            <div className="space-y-3">
              <div className="flex w-fit items-center gap-1 rounded-lg bg-slate-100 p-1 text-[11px] dark:bg-slate-800">
                <button
                  type="button"
                  onClick={() => setFaqMode('single')}
                  className={`rounded-md px-2.5 py-1 font-medium cursor-pointer ${
                    faqMode === 'single' ? 'bg-white text-amber-600 shadow-2xs dark:bg-slate-900 dark:text-amber-400' : 'text-slate-500'
                  }`}
                >
                  单条录入
                </button>
                <button
                  type="button"
                  onClick={() => setFaqMode('bulk')}
                  className={`rounded-md px-2.5 py-1 font-medium cursor-pointer ${
                    faqMode === 'bulk' ? 'bg-white text-amber-600 shadow-2xs dark:bg-slate-900 dark:text-amber-400' : 'text-slate-500'
                  }`}
                >
                  批量粘贴 (JSON / TSV)
                </button>
              </div>

              {faqMode === 'single' ? (
                <div className="space-y-3">
                  <label className="block space-y-1">
                    <span className="font-medium text-slate-700 dark:text-slate-300">标准问题</span>
                    <input
                      value={faqQuestion}
                      onChange={(e) => setFaqQuestion(e.target.value)}
                      placeholder="例如：如何申请生产环境只读账号？"
                      className="h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-slate-900 focus:border-amber-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="font-medium text-slate-700 dark:text-slate-300">相似问法（可选，每行一条）</span>
                    <textarea
                      rows={2}
                      value={faqSimilar}
                      onChange={(e) => setFaqSimilar(e.target.value)}
                      placeholder={'怎么开生产库只读权限？\n线上查数账号去哪申请'}
                      className="w-full rounded-lg border border-slate-200 bg-white p-2.5 text-slate-900 focus:border-amber-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="font-medium text-slate-700 dark:text-slate-300">
                      负例问题（可选，每行一条，精确命中时不返回该条 FAQ）
                    </span>
                    <textarea
                      rows={2}
                      value={faqNegative}
                      onChange={(e) => setFaqNegative(e.target.value)}
                      placeholder={'如何申请生产库写入权限？\n怎么导出明文密码'}
                      className="w-full rounded-lg border border-slate-200 bg-white p-2.5 text-slate-900 focus:border-amber-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="font-medium text-slate-700 dark:text-slate-300">标准答案</span>
                    <textarea
                      rows={4}
                      value={faqAnswer}
                      onChange={(e) => setFaqAnswer(e.target.value)}
                      placeholder="填写可直接返回给用户的完整标准答案…"
                      className="w-full rounded-lg border border-slate-200 bg-white p-2.5 text-slate-900 focus:border-amber-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                    />
                  </label>
                </div>
              ) : (
                <div className="space-y-2">
                  <p className="text-[11px] text-slate-500">
                    支持每行一条 <code className="rounded bg-slate-100 px-1 dark:bg-slate-800">问题 | 答案</code>（也兼容从 Excel 粘贴的 Tab 或 <code className="rounded bg-slate-100 px-1 dark:bg-slate-800">::</code> 分隔），或粘贴 JSON 数组：
                    <code className="rounded bg-slate-100 px-1 dark:bg-slate-800">[{`{"question":"...","answer":"...","similar_questions":["..."],"negative_questions":["..."]}`}]</code>（单次最多 100 条）。
                  </p>
                  <textarea
                    rows={8}
                    value={faqBulkText}
                    onChange={(e) => setFaqBulkText(e.target.value)}
                    placeholder={'如何重置密码？ | 请在登录页点击忘记密码并验证邮箱。\n支持哪些文件格式？ | 支持 MD、TXT、PDF、DOCX、XLSX、PPTX、HTML、图片、CSV、JSON。'}
                    className="w-full rounded-lg border border-slate-200 bg-white p-3 font-mono text-xs text-slate-900 focus:border-amber-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                  />
                </div>
              )}
            </div>
          )}
        </div>

        <footer className="flex shrink-0 items-center justify-end gap-2 border-t border-slate-200 px-5 py-3 dark:border-slate-800">
          <Button type="button" variant="outline" size="sm" disabled={submitting} onClick={onClose} className="cursor-pointer">
            取消
          </Button>
          <Button
            type="button"
            size="sm"
            disabled={!canConfirm || submitting}
            onClick={handleConfirm}
            className="bg-sky-600 text-white hover:bg-sky-500 cursor-pointer"
          >
            {submitting && <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />}
            {submitting
              ? '处理中…'
              : tab === 'upload'
              ? `开始上传 (${files.length})`
              : tab === 'url'
              ? '抓取并导入'
              : tab === 'manual'
              ? '保存文档'
              : '录入 FAQ'}
          </Button>
        </footer>
      </div>
    </div>
  )
}
