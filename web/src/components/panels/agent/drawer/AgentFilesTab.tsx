import React, { useCallback, useEffect, useState } from 'react'
import {
  FolderArchive,
  Loader2,
  Sparkles,
  Archive,
  Eye,
  Download,
  Trash2,
  ShieldAlert,
  ShieldCheck,
  RefreshCw,
  ArrowUpRight,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { authHeaders, downloadWithAuth } from '@/lib/auth'
import { extractApiError } from '@/lib/http'
import { useApiStore } from '@/stores/apiStore'
import { isPreviewableArtifact, type PreviewableArtifactFile } from '../ArtifactPreviewDrawer'
import { BotFileItem } from './types'

interface QuarantineItem {
  quarantine_id: string
  filename: string
  stored_name?: string
  size: number
  sha256: string
  content_type?: string
  source_url?: string
  scan?: {
    status?: string
    engine?: string
    detail?: string
  }
  created_at?: string
}

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

interface AgentFilesTabProps {
  activeBotId?: string
  botFiles: BotFileItem[]
  isLoadingFiles: boolean
  isCleaningFiles: boolean
  onCleanupOrphanFiles: () => void
  onExportAllFiles: () => void
  onDeleteBotFile: (filename: string) => void
  onBatchDeleteBotFiles?: (filenames: string[]) => Promise<boolean> | void
  onRefreshFiles?: () => void
  onPreviewImage: (file: { url: string; name: string }) => void
  onPreviewArtifact?: (file: PreviewableArtifactFile) => void
  getAttachmentIcon: (category?: string, type?: string) => React.ReactNode
}

export const AgentFilesTab: React.FC<AgentFilesTabProps> = ({
  activeBotId,
  botFiles,
  isLoadingFiles,
  isCleaningFiles,
  onCleanupOrphanFiles,
  onExportAllFiles,
  onDeleteBotFile,
  onBatchDeleteBotFiles,
  onRefreshFiles,
  onPreviewImage,
  onPreviewArtifact,
  getAttachmentIcon,
}) => {
  const showToast = useApiStore((state) => state.showToast)
  const [selectedNames, setSelectedNames] = useState<string[]>([])
  const [isBatchDeleting, setIsBatchDeleting] = useState(false)
  const [quarantineItems, setQuarantineItems] = useState<QuarantineItem[]>([])
  const [isLoadingQuarantine, setIsLoadingQuarantine] = useState(false)
  const [busyQuarantineId, setBusyQuarantineId] = useState<string | null>(null)

  const fetchQuarantine = useCallback(async () => {
    if (!activeBotId) {
      setQuarantineItems([])
      return
    }
    setIsLoadingQuarantine(true)
    try {
      const res = await fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/browser/quarantine`, {
        headers: authHeaders(),
      })
      if (!res.ok) return
      const data = await res.json()
      setQuarantineItems(Array.isArray(data?.items) ? data.items : [])
    } catch {
      // Ignore silent background quarantine fetch errors
    } finally {
      setIsLoadingQuarantine(false)
    }
  }, [activeBotId])

  useEffect(() => {
    void fetchQuarantine()
  }, [fetchQuarantine])

  useEffect(() => {
    const existing = new Set(botFiles.map((f) => f.name))
    setSelectedNames((prev) => prev.filter((name) => existing.has(name)))
  }, [botFiles])

  const handlePromoteQuarantine = async (item: QuarantineItem) => {
    if (!activeBotId) return
    setBusyQuarantineId(item.quarantine_id)
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/browser/quarantine/${encodeURIComponent(item.quarantine_id)}/promote`,
        { method: 'POST', headers: authHeaders() },
      )
      if (!res.ok) {
        throw new Error(await extractApiError(res, '移入工作区失败'))
      }
      showToast({ type: 'success', message: `已将 ${item.filename} 移入工作区` })
      await fetchQuarantine()
      onRefreshFiles?.()
    } catch (error) {
      showToast({
        type: 'error',
        message: error instanceof Error ? error.message : '移入工作区失败',
      })
    } finally {
      setBusyQuarantineId(null)
    }
  }

  const handleDeleteQuarantine = async (item: QuarantineItem) => {
    if (!activeBotId) return
    setBusyQuarantineId(item.quarantine_id)
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/browser/quarantine/${encodeURIComponent(item.quarantine_id)}`,
        { method: 'DELETE', headers: authHeaders() },
      )
      if (!res.ok) {
        throw new Error(await extractApiError(res, '删除隔离区文件失败'))
      }
      showToast({ type: 'success', message: `已删除隔离文件 ${item.filename}` })
      await fetchQuarantine()
    } catch (error) {
      showToast({
        type: 'error',
        message: error instanceof Error ? error.message : '删除隔离区文件失败',
      })
    } finally {
      setBusyQuarantineId(null)
    }
  }

  const allSelected = botFiles.length > 0 && selectedNames.length === botFiles.length
  const toggleSelect = (name: string) => {
    setSelectedNames((prev) =>
      prev.includes(name) ? prev.filter((item) => item !== name) : [...prev, name],
    )
  }
  const handleRunBatchDelete = async () => {
    if (!onBatchDeleteBotFiles || selectedNames.length === 0) return
    setIsBatchDeleting(true)
    try {
      const ok = await onBatchDeleteBotFiles(selectedNames)
      if (ok !== false) setSelectedNames([])
    } finally {
      setIsBatchDeleting(false)
    }
  }
  return (
    <div className="space-y-3">
      <div className="p-2.5 rounded-xl bg-blue-50 dark:bg-blue-950/40 border border-blue-200 dark:border-blue-800 text-[11px] text-blue-800 dark:text-blue-300 leading-relaxed">
        📁 <strong>产出物与文件中心 (Artifact & File Hub)</strong>：当前智能体接收的所有用户附件，以及通过 Python 沙箱数据清洗、报表统计所生成的文件均持久化在此。可按需下载或一键打包导出。
      </div>

      {/* 工具操作栏 */}
      <div className="flex flex-wrap items-center justify-between gap-2 p-2 rounded-xl bg-slate-50 dark:bg-slate-950/60 border border-slate-200 dark:border-slate-800">
        <div className="flex items-center gap-2 text-[11px] text-slate-500 font-mono">
          {botFiles.length > 0 && onBatchDeleteBotFiles && (
            <label className="inline-flex items-center gap-1 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={allSelected}
                onChange={() => setSelectedNames(allSelected ? [] : botFiles.map((f) => f.name))}
                className="rounded border-slate-300"
              />
              <span>全选</span>
            </label>
          )}
          <span>共 {botFiles.length} 个文件</span>
          {isLoadingFiles && <Loader2 className="h-3 w-3 animate-spin text-blue-500" />}
        </div>
        <div className="flex items-center gap-1.5">
          {selectedNames.length > 0 && onBatchDeleteBotFiles && (
            <Button
              size="sm"
              variant="outline"
              disabled={isBatchDeleting}
              onClick={() => void handleRunBatchDelete()}
              className="h-6 px-2 text-[10px] gap-1 cursor-pointer text-rose-600 border-rose-200 hover:bg-rose-50 dark:border-rose-800 dark:hover:bg-rose-950/50"
            >
              {isBatchDeleting ? <Loader2 className="h-2.5 w-2.5 animate-spin" /> : <Trash2 className="h-2.5 w-2.5" />}
              <span>批量删除 ({selectedNames.length})</span>
            </Button>
          )}
          <Button
            size="sm"
            variant="outline"
            onClick={onCleanupOrphanFiles}
            disabled={isCleaningFiles || botFiles.length === 0}
            className="h-6 px-2 text-[10px] gap-1 cursor-pointer text-amber-600 dark:text-amber-400 border-amber-200 dark:border-amber-800 hover:bg-amber-50 dark:hover:bg-amber-950/50"
            title="扫描并清理未在历史会话中引用的废弃孤儿文件"
          >
            {isCleaningFiles ? <Loader2 className="h-2.5 w-2.5 animate-spin" /> : <Sparkles className="h-2.5 w-2.5" />}
            <span>清理孤儿文件</span>
          </Button>

          <Button
            size="sm"
            variant="outline"
            onClick={onExportAllFiles}
            disabled={botFiles.length === 0}
            className="h-6 px-2 text-[10px] gap-1 cursor-pointer text-blue-600 dark:text-blue-400 border-blue-200 dark:border-blue-800 hover:bg-blue-50 dark:hover:bg-blue-950/50"
            title="打包导出该智能体下的全部文件为 ZIP 压缩包"
          >
            <Archive className="h-2.5 w-2.5" />
            <span>打包下载 (.zip)</span>
          </Button>
        </div>
      </div>

      {/* 文件列表 */}
      {botFiles.length === 0 ? (
        <div className="text-center py-10 text-slate-400 text-xs space-y-1">
          <FolderArchive className="h-8 w-8 mx-auto text-slate-300 dark:text-slate-600 stroke-[1.5]" />
          <div className="font-semibold text-slate-500">暂无任何文件</div>
          <div className="text-[11px]">上传附件或让智能体运行脚本生成报表后，将在此持久化汇聚。</div>
        </div>
      ) : (
        <div className="space-y-2">
          {botFiles.map((f) => (
            <div
              key={f.name}
              className="p-2.5 rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-2xs flex items-center justify-between gap-2.5 group hover:border-blue-300 dark:hover:border-blue-700 transition-colors"
            >
              <div className="flex items-center gap-2.5 min-w-0 flex-1">
                {onBatchDeleteBotFiles && (
                  <input
                    type="checkbox"
                    checked={selectedNames.includes(f.name)}
                    onChange={() => toggleSelect(f.name)}
                    className="rounded border-slate-300 shrink-0 cursor-pointer"
                    aria-label={`选择 ${f.original_name}`}
                  />
                )}
                <div className="w-8 h-8 rounded-lg bg-blue-50 dark:bg-blue-950/70 border border-blue-100 dark:border-blue-900 flex items-center justify-center shrink-0">
                  {getAttachmentIcon(f.category, f.type)}
                </div>
                <div className="min-w-0 flex-1">
                  <div className="text-xs font-semibold text-slate-800 dark:text-slate-200 truncate flex items-center gap-1.5" title={f.original_name}>
                    <span>{f.original_name}</span>
                    {f.is_referenced ? (
                      <span className="text-[9px] px-1 py-0.2 rounded bg-emerald-50 dark:bg-emerald-950/60 border border-emerald-200 dark:border-emerald-800 text-emerald-600 dark:text-emerald-400 shrink-0">
                        会话引用
                      </span>
                    ) : (
                      <span className="text-[9px] px-1 py-0.2 rounded bg-amber-50 dark:bg-amber-950/60 border border-amber-200 dark:border-amber-800 text-amber-600 dark:text-amber-400 shrink-0">
                        未引用孤儿
                      </span>
                    )}
                  </div>
                  <div className="text-[10px] text-slate-400 flex items-center gap-2 mt-0.5 font-mono">
                    <span>{f.size_formatted}</span>
                    <span>·</span>
                    <span>{f.type.toUpperCase()}</span>
                    <span>·</span>
                    <span>{f.created_at?.slice(0, 16).replace('T', ' ')}</span>
                  </div>
                </div>
              </div>

              <div className="flex items-center gap-1 shrink-0">
                {isPreviewableArtifact(f.original_name, f.type, f.category) && (
                  <button
                    type="button"
                    onClick={() => {
                      if (f.category === 'image' && !onPreviewArtifact) {
                        onPreviewImage({ url: f.url, name: f.original_name })
                      } else if (onPreviewArtifact) {
                        onPreviewArtifact({
                          url: f.url,
                          name: f.original_name,
                          type: f.type,
                          category: f.category,
                          size_formatted: f.size_formatted,
                        })
                      } else {
                        onPreviewImage({ url: f.url, name: f.original_name })
                      }
                    }}
                    className="p-1 rounded-lg hover:bg-blue-50 dark:hover:bg-blue-950/60 text-slate-400 hover:text-blue-600 transition-colors cursor-pointer"
                    title="在线预览"
                  >
                    <Eye className="h-3.5 w-3.5" />
                  </button>
                )}
                <button
                  type="button"
                  onClick={() =>
                    downloadWithAuth(f.url, f.original_name).catch((error) =>
                      showToast({ type: 'error', message: error?.message || '下载文件失败' })
                    )
                  }
                  className="p-1 rounded-lg hover:bg-blue-50 dark:hover:bg-blue-950/60 text-slate-400 hover:text-blue-600 transition-colors cursor-pointer"
                  title="下载原文件"
                >
                  <Download className="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  onClick={() => onDeleteBotFile(f.name)}
                  className="p-1 rounded-lg hover:bg-rose-50 dark:hover:bg-rose-950/60 text-slate-400 hover:text-rose-600 transition-colors cursor-pointer"
                  title="彻底删除文件"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {/* 浏览器下载隔离区 */}
      {quarantineItems.length > 0 && (
        <div className="pt-2 border-t border-slate-200 dark:border-slate-800 space-y-2">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 text-[11px] font-semibold text-amber-700 dark:text-amber-300">
              <ShieldAlert className="h-3.5 w-3.5" />
              <span>浏览器下载隔离区 ({quarantineItems.length})</span>
            </div>
            <button
              type="button"
              onClick={() => void fetchQuarantine()}
              disabled={isLoadingQuarantine}
              className="inline-flex items-center gap-1 text-[10px] text-slate-500 hover:text-slate-700 dark:hover:text-slate-300 cursor-pointer"
              title="刷新隔离区"
            >
              <RefreshCw className={`h-3 w-3 ${isLoadingQuarantine ? 'animate-spin' : ''}`} />
              <span>刷新</span>
            </button>
          </div>
          <div className="space-y-2">
            {quarantineItems.map((item) => {
              const scanStatus = (item.scan?.status || 'not_scanned').toLowerCase()
              const isClean = scanStatus === 'clean'
              const isBusy = busyQuarantineId === item.quarantine_id
              return (
                <div
                  key={item.quarantine_id}
                  className="p-2.5 rounded-xl border border-amber-200 dark:border-amber-800/80 bg-amber-50/40 dark:bg-amber-950/20 space-y-1.5"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="text-xs font-semibold text-slate-800 dark:text-slate-100 truncate flex items-center gap-1.5" title={item.filename}>
                        <span className="truncate">{item.filename}</span>
                        {isClean ? (
                          <span className="inline-flex items-center gap-0.5 text-[9px] px-1.5 py-0.2 rounded bg-emerald-50 dark:bg-emerald-950/60 border border-emerald-200 dark:border-emerald-800 text-emerald-700 dark:text-emerald-300 shrink-0">
                            <ShieldCheck className="h-2.5 w-2.5" />
                            <span>已扫安全</span>
                          </span>
                        ) : (
                          <span className="inline-flex items-center gap-0.5 text-[9px] px-1.5 py-0.2 rounded bg-slate-100 dark:bg-slate-800 border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 shrink-0">
                            <span>未扫描</span>
                          </span>
                        )}
                      </div>
                      <div className="text-[10px] text-slate-500 dark:text-slate-400 font-mono flex flex-wrap items-center gap-1.5 mt-0.5">
                        <span>{formatBytes(item.size)}</span>
                        <span>·</span>
                        <span title={item.sha256}>SHA256:{item.sha256?.slice(0, 12)}</span>
                      </div>
                      {item.source_url && (
                        <div className="text-[10px] text-slate-400 truncate font-mono" title={item.source_url}>
                          来源：{item.source_url}
                        </div>
                      )}
                    </div>
                  </div>
                  <div className="flex items-center justify-end gap-1.5">
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={isBusy}
                      onClick={() => void handlePromoteQuarantine(item)}
                      className="h-6 px-2 text-[10px] gap-1 cursor-pointer text-emerald-700 dark:text-emerald-300 border-emerald-200 dark:border-emerald-800 hover:bg-emerald-50 dark:hover:bg-emerald-950/50"
                    >
                      {isBusy ? <Loader2 className="h-2.5 w-2.5 animate-spin" /> : <ArrowUpRight className="h-2.5 w-2.5" />}
                      <span>移入工作区</span>
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={isBusy}
                      onClick={() => void handleDeleteQuarantine(item)}
                      className="h-6 px-2 text-[10px] gap-1 cursor-pointer text-rose-600 dark:text-rose-400 border-rose-200 dark:border-rose-800 hover:bg-rose-50 dark:hover:bg-rose-950/50"
                    >
                      <Trash2 className="h-2.5 w-2.5" />
                      <span>删除</span>
                    </Button>
                  </div>
                </div>
              )
            })}
          </div>
        </div>
      )}
    </div>
  )
}
