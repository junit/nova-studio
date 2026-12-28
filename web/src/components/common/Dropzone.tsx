import React, { useEffect, useState, useRef } from 'react'
import { motion } from 'framer-motion'
import { AlertCircle, Upload, FileSpreadsheet, CheckCircle2, RefreshCw, X } from 'lucide-react'
import { useBatchStore } from '@/stores/batchStore'
import { useApiStore } from '@/stores/apiStore'
import { authHeaders } from '@/lib/auth'
import { extractApiError } from '@/lib/http'

interface DropzoneProps {
  onFileUploaded?: (data: any) => void
}

export const Dropzone: React.FC<DropzoneProps> = ({ onFileUploaded }) => {
  const { setItems, addLog, fileName, items } = useBatchStore()
  const [isUploading, setIsUploading] = useState(false)
  const [isDragOver, setIsDragOver] = useState(false)
  const [uploadError, setUploadError] = useState<string | null>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    setUploadError(null)
  }, [items.length, fileName])

  const reportError = (msg: string, prefix = '解析失败: ') => {
    setUploadError(msg)
    addLog('FAILED', prefix + msg)
    useApiStore.getState().showToast({ type: 'error', message: msg })
  }

  const uploadFile = async (file: File) => {
    setIsUploading(true)
    setUploadError(null)
    addLog('INFO', `正在上传解析文件: ${file.name} (${(file.size / 1024).toFixed(1)} KB)...`)

    const formData = new FormData()
    formData.append('file', file)

    try {
      const res = await fetch('/api/batch/upload', {
        method: 'POST',
        headers: authHeaders(),
        body: formData,
      })
      if (!res.ok) {
        const msg = await extractApiError(res, '上传文件解析失败')
        reportError(msg)
        return
      }
      const json = await res.json()
      if (json.status === 'success') {
        setItems(json.rows, json.filename)
        addLog(
          'SUCCESS',
          `成功解析 ${json.filename}，共识别 ${json.total_rows} 行数据，字段列: [${json.columns.join(
            ', '
          )}]`
        )
        if (onFileUploaded) onFileUploaded(json)
      } else {
        const msg = json.detail || json.message || '上传文件解析失败'
        reportError(msg)
      }
    } catch (e: any) {
      reportError(e?.message || '网络连接失败', '上传异常: ')
    } finally {
      setIsUploading(false)
    }
  }

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault()
    setIsDragOver(false)
    if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
      uploadFile(e.dataTransfer.files[0])
    }
  }

  const compactLoaded = Boolean(fileName) && !isDragOver

  return (
    <div className="space-y-1.5">
      <div
        onDragOver={(e) => {
          e.preventDefault()
          setIsDragOver(true)
        }}
        onDragLeave={() => setIsDragOver(false)}
        onDrop={handleDrop}
        onClick={() => fileInputRef.current?.click()}
        className={`group relative cursor-pointer transition-all rounded-2xl border-2 border-dashed ${
          compactLoaded
            ? 'flex items-center justify-between gap-3 px-3.5 py-2 border-emerald-300 bg-emerald-50/40 hover:bg-emerald-50/70 dark:border-emerald-800 dark:bg-emerald-950/30 dark:hover:bg-emerald-950/50'
            : `flex flex-col items-center justify-center p-6 text-center ${
                isDragOver
                  ? 'border-blue-500 bg-blue-50/70 dark:bg-blue-950/40 shadow-lg shadow-blue-500/10 scale-[1.005]'
                  : 'border-slate-200 bg-white hover:border-blue-400 hover:bg-blue-50/20 dark:border-slate-800 dark:bg-slate-900/60 dark:hover:border-blue-500 dark:hover:bg-slate-800/50'
              }`
        }`}
      >
        <input
          ref={fileInputRef}
          type="file"
          accept=".xlsx,.xls,.csv,.json"
          className="hidden"
          onChange={(e) => {
            const file = e.target.files?.[0]
            e.target.value = ''
            if (file) {
              uploadFile(file)
            }
          }}
        />

        {compactLoaded ? (
          <>
            <div className="flex items-center gap-2.5 min-w-0">
              <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-emerald-100 text-emerald-600 dark:bg-emerald-950/60 dark:text-emerald-400">
                <FileSpreadsheet className="h-4 w-4" />
              </div>
              <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 min-w-0 text-xs">
                <span className="inline-flex items-center gap-1 font-bold text-emerald-800 dark:text-emerald-300 truncate">
                  <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
                  <span className="truncate">已载入：{fileName}</span>
                </span>
                <span className="text-[11px] text-emerald-700/80 dark:text-emerald-400 font-mono shrink-0">
                  {items.length} 条记录
                </span>
              </div>
            </div>
            <span className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-emerald-300/80 bg-white/80 dark:bg-slate-900/70 dark:border-emerald-800 text-[11px] font-semibold text-emerald-700 dark:text-emerald-300 shrink-0 group-hover:bg-emerald-100/70 dark:group-hover:bg-emerald-900/40">
              <RefreshCw className={`h-3 w-3 ${isUploading ? 'animate-spin' : ''}`} />
              <span>{isUploading ? '解析中...' : '替换文件'}</span>
            </span>
          </>
        ) : (
          <>
            <motion.div
              animate={{ scale: isDragOver ? 1.1 : 1 }}
              transition={{ duration: 0.15 }}
              className="flex h-12 w-12 items-center justify-center rounded-2xl mb-2.5 transition-colors bg-blue-50 text-blue-600 group-hover:bg-blue-100 dark:bg-blue-950/60 dark:text-blue-400 dark:group-hover:bg-blue-900/40"
            >
              <Upload className="h-6 w-6" />
            </motion.div>

            <div>
              <p className="text-xs font-bold text-slate-700 dark:text-slate-200 group-hover:text-blue-600 dark:group-hover:text-blue-400">
                {isUploading ? '正在极速解析文件中...' : '拖放 Excel (.xlsx/.xls) / CSV / JSON 文件到此处'}
              </p>
              <p className="text-[11px] text-slate-400 dark:text-slate-500 mt-1">
                支持一键智能解析列名与数据，或点击直接浏览本地文件
              </p>
            </div>
          </>
        )}
      </div>

      {uploadError && (
        <div
          role="alert"
          className="flex items-center justify-between gap-2 rounded-xl border border-rose-200 bg-rose-50/80 px-3 py-1.5 text-[11px] text-rose-700 dark:border-rose-900/60 dark:bg-rose-950/40 dark:text-rose-300"
        >
          <div className="flex items-center gap-1.5 min-w-0">
            <AlertCircle className="h-3.5 w-3.5 shrink-0" />
            <span className="break-all">{uploadError}</span>
          </div>
          <button
            type="button"
            onClick={() => setUploadError(null)}
            aria-label="关闭上传错误提示"
            className="rounded p-0.5 text-rose-500 hover:bg-rose-200/60 dark:hover:bg-rose-900/50 cursor-pointer shrink-0"
          >
            <X className="h-3 w-3" />
          </button>
        </div>
      )}
    </div>
  )
}
