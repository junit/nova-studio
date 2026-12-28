import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  Camera,
  Cloud,
  FileDiff,
  FilePlus2,
  FolderOpen,
  GitBranch,
  History,
  Loader2,
  RefreshCw,
  RotateCcw,
  Save,
  Trash2,
  Upload,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { getAccessToken } from '@/lib/auth'

export interface SessionBranchItem {
  branch_id: string
  bot_id: string
  name: string
  parent_branch_id: string
  fork_message_id: string
  is_active: boolean
  message_count: number
  workspace_tree_id: string
  created_at: number
  updated_at: number
}

export interface WorkspaceSnapshotItem {
  snapshot_id: string
  bot_id: string
  run_id: string
  step_number: number
  kind: string
  tree_id: string
  label: string
  summary?: { changed_files?: number }
  created_at: number
}

export interface WorkspaceSnapshotDiff {
  from_tree: string
  to_tree: string
  changed: boolean
  files: Array<{ path: string; status: string; added: number; deleted: number }>
  patch: string
  truncated: boolean
}

export interface WorkspaceFileItem {
  path: string
  uri: string
  area: string
  size_bytes: number
  sha256: string
  content_type: string
  storage_backend: string
  cloud_synced: boolean
  hydrated: boolean
  updated_at: number
}

export interface WorkspaceStorageStatus {
  backend: string
  is_cloud: boolean
  configured: boolean
  endpoint?: string
  bucket?: string
  region?: string
  prefix?: string
  file_count: number
  total_bytes: number
  areas?: Record<string, number>
}

interface AgentBranchSnapshotDialogProps {
  isOpen: boolean
  activeBotId: string
  activeBotName: string
  initialTab?: 'workspace' | 'branches' | 'snapshots'
  onClose: () => void
  onReloadHistory: () => Promise<void> | void
  onReloadFiles?: () => Promise<void> | void
  showToast: (toast: { type: 'success' | 'error' | 'warning' | 'info'; message: string }) => void
}

const WORKSPACE_AREA_LABELS: Record<string, string> = {
  all: '全部',
  notes: '沉淀 notes',
  drafts: '草稿 drafts',
  scripts: '脚本 scripts',
  outputs: '成品 outputs',
  inputs: '输入 inputs',
}

const STORAGE_BACKEND_LABELS: Record<string, string> = {
  local: '本地存储',
  db: '数据库云同步',
  s3: 'S3 云存储',
}

function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

const SNAPSHOT_KIND_LABELS: Record<string, string> = {
  pre_mutation: '变更前基线',
  post_step: '步骤后',
  manual: '手动',
  branch_fork: '分叉快照',
  pre_revert_backup: '回退前备份',
  pre_switch_backup: '切分支前备份',
}

function formatTs(ts: number): string {
  if (!ts) return '-'
  try {
    return new Date(ts * 1000).toLocaleString()
  } catch {
    return '-'
  }
}

export function AgentBranchSnapshotDialog({
  isOpen,
  activeBotId,
  activeBotName,
  initialTab = 'branches',
  onClose,
  onReloadHistory,
  onReloadFiles,
  showToast,
}: AgentBranchSnapshotDialogProps) {
  const [tab, setTab] = useState<'workspace' | 'branches' | 'snapshots'>(initialTab)
  const [branches, setBranches] = useState<SessionBranchItem[]>([])
  const [snapshots, setSnapshots] = useState<WorkspaceSnapshotItem[]>([])
  const [wsFiles, setWsFiles] = useState<WorkspaceFileItem[]>([])
  const [wsStorage, setWsStorage] = useState<WorkspaceStorageStatus | null>(null)
  const [wsArea, setWsArea] = useState<string>('all')
  const [selectedWsPath, setSelectedWsPath] = useState<string>('')
  const [wsDraftContent, setWsDraftContent] = useState<string>('')
  const [wsIsText, setWsIsText] = useState<boolean>(true)
  const [newWsPath, setNewWsPath] = useState<string>('')
  const [loadingWsFile, setLoadingWsFile] = useState<boolean>(false)
  const [loading, setLoading] = useState(false)
  const [busyKey, setBusyKey] = useState<string | null>(null)
  const [snapshotLabel, setSnapshotLabel] = useState('')
  const [expandedDiffId, setExpandedDiffId] = useState<string | null>(null)
  const [diffMap, setDiffMap] = useState<Record<string, WorkspaceSnapshotDiff>>({})
  const [loadingDiffId, setLoadingDiffId] = useState<string | null>(null)
  const [error, setError] = useState('')

  const epochRef = useRef(0)
  const identityRef = useRef(getAccessToken())
  const wsUploadInputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    if (isOpen) {
      setTab(initialTab)
      setExpandedDiffId(null)
    }
  }, [isOpen, initialTab])

  useEffect(() => {
    if (!isOpen) return
    identityRef.current = getAccessToken()
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [isOpen, onClose])

  const loadAll = useCallback(async () => {
    if (!activeBotId) return
    const reqId = ++epochRef.current
    setLoading(true)
    setError('')
    try {
      const [brResp, snResp, wsResp] = await Promise.all([
        fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/branches`, {
          credentials: 'same-origin',
        }),
        fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/snapshots?limit=50`, {
          credentials: 'same-origin',
        }),
        fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/workspace`, {
          credentials: 'same-origin',
        }),
      ])
      const [brData, snData, wsData] = await Promise.all([
        brResp.json().catch(() => ({})),
        snResp.json().catch(() => ({})),
        wsResp.json().catch(() => ({})),
      ])
      if (reqId !== epochRef.current || identityRef.current !== getAccessToken()) return
      if (!brResp.ok) throw new Error(typeof brData.detail === 'string' ? brData.detail : '加载会话分支失败')
      if (!snResp.ok) throw new Error(typeof snData.detail === 'string' ? snData.detail : '加载工作区快照失败')
      setBranches(Array.isArray(brData.branches) ? (brData.branches as SessionBranchItem[]) : [])
      setSnapshots(Array.isArray(snData.snapshots) ? (snData.snapshots as WorkspaceSnapshotItem[]) : [])
      if (wsResp.ok) {
        setWsFiles(Array.isArray(wsData.files) ? (wsData.files as WorkspaceFileItem[]) : [])
        setWsStorage((wsData.storage as WorkspaceStorageStatus) || null)
      }
    } catch (err) {
      if (reqId === epochRef.current && identityRef.current === getAccessToken()) {
        setError(err instanceof Error ? err.message : '加载分支与快照失败')
      }
    } finally {
      if (reqId === epochRef.current) setLoading(false)
    }
  }, [activeBotId])

  useEffect(() => {
    if (!isOpen || !activeBotId) return
    void loadAll()
  }, [isOpen, activeBotId, loadAll])

  async function handleSwitchBranch(branch: SessionBranchItem, restoreWorkspace: boolean) {
    if (busyKey) return
    setBusyKey(`switch:${branch.branch_id}:${restoreWorkspace ? 'ws' : 'msg'}`)
    try {
      const resp = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/branches/${encodeURIComponent(branch.branch_id)}/switch`,
        {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ restore_workspace: restoreWorkspace }),
        },
      )
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '切换分支失败')
      await onReloadHistory()
      if (restoreWorkspace) {
        await onReloadFiles?.()
      }
      setDiffMap({})
      setExpandedDiffId(null)
      await loadAll()
      showToast({
        type: 'success',
        message: restoreWorkspace
          ? `已切换至分支「${branch.name}」并恢复关联工作区文件`
          : `已切换至分支「${branch.name}」`,
      })
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '切换分支失败' })
    } finally {
      setBusyKey(null)
    }
  }

  async function handleDeleteBranch(branch: SessionBranchItem) {
    if (busyKey || branch.is_active) return
    setBusyKey(`del:${branch.branch_id}`)
    try {
      const resp = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/branches/${encodeURIComponent(branch.branch_id)}`,
        { method: 'DELETE', credentials: 'same-origin' },
      )
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '删除分支失败')
      setBranches((prev) => prev.filter((item) => item.branch_id !== branch.branch_id))
      showToast({ type: 'success', message: `已删除分支「${branch.name}」` })
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '删除分支失败' })
    } finally {
      setBusyKey(null)
    }
  }

  async function handleCreateSnapshot() {
    if (busyKey) return
    setBusyKey('create_snapshot')
    try {
      const resp = await fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/snapshots`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ label: snapshotLabel.trim() || '手动快照' }),
      })
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '创建快照失败')
      setSnapshotLabel('')
      await loadAll()
      showToast({ type: 'success', message: '已创建工作区快照' })
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '创建快照失败' })
    } finally {
      setBusyKey(null)
    }
  }

  async function handleToggleDiff(snapshotId: string) {
    if (expandedDiffId === snapshotId) {
      setExpandedDiffId(null)
      return
    }
    setExpandedDiffId(snapshotId)
    if (diffMap[snapshotId]) return
    setLoadingDiffId(snapshotId)
    try {
      const resp = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/snapshots/${encodeURIComponent(snapshotId)}/diff`,
        { credentials: 'same-origin' },
      )
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '计算差异失败')
      if (data.diff) {
        setDiffMap((prev) => ({ ...prev, [snapshotId]: data.diff as WorkspaceSnapshotDiff }))
      }
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '计算差异失败' })
      setExpandedDiffId(null)
    } finally {
      setLoadingDiffId(null)
    }
  }

  async function handleRevertSnapshot(snapshot: WorkspaceSnapshotItem) {
    if (busyKey) return
    setBusyKey(`revert:${snapshot.snapshot_id}`)
    try {
      const resp = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/snapshots/${encodeURIComponent(snapshot.snapshot_id)}/revert`,
        { method: 'POST', credentials: 'same-origin' },
      )
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '回退快照失败')
      setDiffMap({})
      setExpandedDiffId(null)
      await onReloadFiles?.()
      await loadAll()
      showToast({
        type: 'success',
        message: '已回退工作区文件（已自动保存回退前备份快照，可随时撤销）',
      })
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '回退快照失败' })
    } finally {
      setBusyKey(null)
    }
  }

  async function handleOpenWsFile(path: string) {
    setSelectedWsPath(path)
    setLoadingWsFile(true)
    try {
      const resp = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/workspace/file?path=${encodeURIComponent(path)}`,
        { credentials: 'same-origin' },
      )
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '读取工作区文件失败')
      const file = data.file || {}
      setWsIsText(Boolean(file.is_text !== false))
      setWsDraftContent(String(file.content || ''))
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '读取工作区文件失败' })
    } finally {
      setLoadingWsFile(false)
    }
  }

  async function handleSaveWsFile(targetPath?: string, contentOverride?: string) {
    const path = (targetPath || selectedWsPath).trim()
    if (!path || busyKey) return
    setBusyKey(`ws_save:${path}`)
    try {
      const resp = await fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/workspace/file`, {
        method: 'PUT',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          path,
          content: contentOverride !== undefined ? contentOverride : wsDraftContent,
          area: wsArea !== 'all' && wsArea !== 'inputs' ? wsArea : 'notes',
        }),
      })
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '保存工作区文件失败')
      const savedPath = String(data.file?.path || path)
      setSelectedWsPath(savedPath)
      setNewWsPath('')
      await loadAll()
      if (contentOverride !== undefined) {
        setWsDraftContent(contentOverride)
        setWsIsText(true)
      }
      showToast({ type: 'success', message: `已保存工作区文件：${savedPath}` })
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '保存工作区文件失败' })
    } finally {
      setBusyKey(null)
    }
  }

  async function handleDeleteWsFile(path: string) {
    if (busyKey) return
    setBusyKey(`ws_del:${path}`)
    try {
      const resp = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/workspace/file?path=${encodeURIComponent(path)}`,
        { method: 'DELETE', credentials: 'same-origin' },
      )
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '删除工作区文件失败')
      if (selectedWsPath === path) {
        setSelectedWsPath('')
        setWsDraftContent('')
      }
      await loadAll()
      showToast({ type: 'success', message: `已删除 ${path}` })
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '删除工作区文件失败' })
    } finally {
      setBusyKey(null)
    }
  }

  async function handleSyncWorkspace() {
    if (busyKey) return
    setBusyKey('ws_sync')
    try {
      const resp = await fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/workspace/sync`, {
        method: 'POST',
        credentials: 'same-origin',
      })
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '云端同步失败')
      const sync = data.sync || {}
      await loadAll()
      showToast({
        type: 'success',
        message: sync.is_cloud
          ? `同步完成：上传 ${sync.pushed || 0}，拉取 ${sync.pulled || 0}`
          : '当前为本地工作区模式（无需云端同步）',
      })
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '云端同步失败' })
    } finally {
      setBusyKey(null)
    }
  }

  async function handleUploadWsFile(file: File | null) {
    if (!file || busyKey) return
    setBusyKey('ws_upload')
    try {
      const formData = new FormData()
      formData.append('file', file)
      const resp = await fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/upload`, {
        method: 'POST',
        credentials: 'same-origin',
        body: formData,
      })
      const data = await resp.json().catch(() => ({}))
      if (!resp.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '上传资料失败')
      await loadAll()
      await onReloadFiles?.()
      const wsPath = data.file?.workspace_path
      showToast({
        type: 'success',
        message: wsPath ? `已上传并同步至工作区：${wsPath}` : `已上传资料：${data.file?.name || file.name}`,
      })
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '上传资料失败' })
    } finally {
      setBusyKey(null)
      if (wsUploadInputRef.current) wsUploadInputRef.current.value = ''
    }
  }

  if (!isOpen) return null

  const filteredWsFiles = wsArea === 'all' ? wsFiles : wsFiles.filter((f) => f.area === wsArea)

  return createPortal(
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 p-4 backdrop-blur-xs"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={tab === 'workspace' ? '智能体工作区' : '会话分支与工作区快照'}
        className="flex max-h-[82vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="flex items-center justify-between border-b border-slate-200 px-5 py-3.5 dark:border-slate-800">
          <div className="min-w-0">
            <h3 className="flex items-center gap-2 text-sm font-semibold text-slate-900 dark:text-slate-100">
              {tab === 'workspace' ? (
                <>
                  <FolderOpen className="h-4 w-4 text-indigo-600 dark:text-indigo-400" />
                  <span>智能体工作区</span>
                </>
              ) : (
                <>
                  <GitBranch className="h-4 w-4 text-indigo-600 dark:text-indigo-400" />
                  <span>会话分支与工作区快照</span>
                </>
              )}
            </h3>
            <p className="mt-0.5 truncate text-[11px] text-slate-500 dark:text-slate-400">
              {tab === 'workspace'
                ? `${activeBotName} · 持久化输入资料、笔记沉淀、草稿脚本与云端同步产物`
                : `${activeBotName} · 无损分叉对话、查看文件 Diff 与一键回退`}
            </p>
          </div>
          <div className="flex items-center gap-1.5">
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={loading}
              onClick={() => void loadAll()}
              className="h-8 w-8 p-0 cursor-pointer"
              title="刷新"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            </Button>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={onClose}
              className="h-8 w-8 p-0 cursor-pointer"
              title="关闭"
            >
              <X className="h-4 w-4" />
            </Button>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2 border-b border-slate-100 px-5 py-2 dark:border-slate-800">
          <button
            type="button"
            onClick={() => setTab('workspace')}
            className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer ${
              tab === 'workspace'
                ? 'bg-indigo-50 text-indigo-700 dark:bg-indigo-950/50 dark:text-indigo-300'
                : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'
            }`}
          >
            <FolderOpen className="h-3.5 w-3.5" />
            <span>工作区文件 ({wsFiles.length})</span>
          </button>
          <button
            type="button"
            onClick={() => setTab('branches')}
            className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer ${
              tab === 'branches'
                ? 'bg-indigo-50 text-indigo-700 dark:bg-indigo-950/50 dark:text-indigo-300'
                : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'
            }`}
          >
            <GitBranch className="h-3.5 w-3.5" />
            <span>会话分支 ({branches.length})</span>
          </button>
          <button
            type="button"
            onClick={() => setTab('snapshots')}
            className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer ${
              tab === 'snapshots'
                ? 'bg-indigo-50 text-indigo-700 dark:bg-indigo-950/50 dark:text-indigo-300'
                : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'
            }`}
          >
            <History className="h-3.5 w-3.5" />
            <span>工作区快照 ({snapshots.length})</span>
          </button>
        </div>

        <div className="flex-1 overflow-y-auto p-5 space-y-3">
          {error && (
            <div className="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-300">
              {error}
            </div>
          )}

          {loading && branches.length === 0 && snapshots.length === 0 && wsFiles.length === 0 ? (
            <div className="flex items-center justify-center py-10 text-xs text-slate-500">
              <Loader2 className="mr-2 h-4 w-4 animate-spin" />
              <span>正在加载...</span>
            </div>
          ) : tab === 'workspace' ? (
            <div className="space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-slate-200 bg-slate-50/70 px-3 py-2 text-[11px] dark:border-slate-800 dark:bg-slate-950/40">
                <div className="min-w-0 flex-1 space-y-0.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="inline-flex items-center gap-1 rounded-md bg-indigo-100 px-2 py-0.5 text-[10px] font-semibold text-indigo-700 dark:bg-indigo-950/60 dark:text-indigo-300">
                      <Cloud className="h-3 w-3" />
                      {STORAGE_BACKEND_LABELS[wsStorage?.backend || 'local'] || wsStorage?.backend || '本地存储'}
                    </span>
                    <span className="text-slate-500 dark:text-slate-400">
                      {wsStorage?.file_count ?? wsFiles.length} 个文件 · {formatBytes(wsStorage?.total_bytes ?? 0)}
                    </span>
                    {wsStorage?.backend === 's3' && wsStorage.bucket && (
                      <span className="rounded bg-slate-200/80 px-1.5 py-0.5 font-mono text-[10px] text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                        s3://{wsStorage.bucket}/{wsStorage.prefix || ''}
                      </span>
                    )}
                  </div>
                  {wsStorage?.backend === 'local' && (
                    <div className="text-[10px] text-slate-400 dark:text-slate-500">
                      本地缓存模式 · 可通过 <code className="font-mono">NOVA_STUDIO_WORKSPACE_STORAGE=db|s3</code> 开启云端同步
                    </div>
                  )}
                </div>
                <div className="flex items-center gap-1.5 shrink-0">
                  <input
                    ref={wsUploadInputRef}
                    type="file"
                    className="hidden"
                    onChange={(e) => void handleUploadWsFile(e.target.files?.[0] || null)}
                  />
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={Boolean(busyKey)}
                    onClick={() => wsUploadInputRef.current?.click()}
                    className="h-7 rounded-lg px-2.5 text-[11px] cursor-pointer"
                  >
                    {busyKey === 'ws_upload' ? (
                      <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                    ) : (
                      <Upload className="mr-1 h-3 w-3" />
                    )}
                    上传资料
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={Boolean(busyKey)}
                    onClick={() => void handleSyncWorkspace()}
                    className="h-7 rounded-lg px-2.5 text-[11px] cursor-pointer"
                  >
                    {busyKey === 'ws_sync' ? (
                      <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                    ) : (
                      <Cloud className="mr-1 h-3 w-3" />
                    )}
                    云同步
                  </Button>
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-1.5">
                {(['all', 'notes', 'drafts', 'scripts', 'outputs', 'inputs'] as const).map((area) => {
                  const areaCount = area === 'all' ? wsFiles.length : (wsStorage?.areas?.[area] ?? wsFiles.filter((f) => f.area === area).length)
                  return (
                    <button
                      key={area}
                      type="button"
                      onClick={() => setWsArea(area)}
                      className={`rounded-md px-2 py-1 text-[10px] font-medium transition-colors cursor-pointer ${
                        wsArea === area
                          ? 'bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900'
                          : 'bg-slate-100 text-slate-600 hover:bg-slate-200 dark:bg-slate-800 dark:text-slate-300'
                      }`}
                    >
                      {WORKSPACE_AREA_LABELS[area]} ({areaCount})
                    </button>
                  )
                })}
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <input
                  type="text"
                  value={newWsPath}
                  onChange={(e) => setNewWsPath(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && newWsPath.trim()) {
                      e.preventDefault()
                      void handleSaveWsFile(newWsPath.trim(), '')
                    }
                  }}
                  placeholder="新建文件路径（如 notes/todo.md、drafts/plan.md）"
                  className="h-8 flex-1 min-w-[180px] rounded-lg border border-slate-200 bg-white px-2.5 text-xs text-slate-900 placeholder:text-slate-400 focus-visible:border-indigo-500 focus-visible:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                />
                <Button
                  type="button"
                  size="sm"
                  disabled={!newWsPath.trim() || Boolean(busyKey)}
                  onClick={() => void handleSaveWsFile(newWsPath.trim(), '')}
                  className="h-8 rounded-lg px-2.5 text-[11px] bg-indigo-600 hover:bg-indigo-500 text-white cursor-pointer"
                >
                  <FilePlus2 className="mr-1 h-3.5 w-3.5" />
                  新建
                </Button>
              </div>

              {filteredWsFiles.length === 0 ? (
                <p className="py-6 text-center text-xs text-slate-400 dark:text-slate-500">
                  当前分区暂无文件；智能体在排查或调研过程中沉淀的笔记、草稿与脚本会自动出现在这里。
                </p>
              ) : (
                <div className="space-y-1.5">
                  {filteredWsFiles.map((file) => {
                    const isSelected = selectedWsPath === file.path
                    return (
                      <div
                        key={file.path}
                        className={`flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs transition-colors ${
                          isSelected
                            ? 'border-indigo-300 bg-indigo-50/50 dark:border-indigo-700 dark:bg-indigo-950/30'
                            : 'border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/60'
                        }`}
                      >
                        <button
                          type="button"
                          onClick={() => void handleOpenWsFile(file.path)}
                          className="min-w-0 flex-1 text-left cursor-pointer"
                        >
                          <div className="flex items-center gap-1.5">
                            <span className="truncate font-mono text-[11px] font-medium text-slate-900 dark:text-slate-100">
                              {file.path}
                            </span>
                            {file.cloud_synced && (
                              <span className="rounded bg-emerald-100 px-1 py-0.5 text-[9px] font-medium text-emerald-700 dark:bg-emerald-900/50 dark:text-emerald-300">
                                云端
                              </span>
                            )}
                          </div>
                          <div className="mt-0.5 text-[10px] text-slate-400">
                            {formatBytes(file.size_bytes)} · {formatTs(file.updated_at)}
                          </div>
                        </button>
                        {file.area !== 'inputs' && (
                          <Button
                            type="button"
                            size="sm"
                            variant="ghost"
                            disabled={Boolean(busyKey)}
                            onClick={() => void handleDeleteWsFile(file.path)}
                            className="h-7 w-7 p-0 text-rose-500 hover:bg-rose-50 dark:hover:bg-rose-950/40 cursor-pointer"
                            title="删除文件"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </Button>
                        )}
                      </div>
                    )
                  })}
                </div>
              )}

              {selectedWsPath && (
                <div className="rounded-xl border border-slate-200 bg-slate-50 p-3 space-y-2 dark:border-slate-800 dark:bg-slate-950">
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate font-mono text-[11px] font-semibold text-slate-700 dark:text-slate-200">
                      {selectedWsPath}
                    </span>
                    {wsIsText && !selectedWsPath.startsWith('inputs/') && (
                      <Button
                        type="button"
                        size="sm"
                        disabled={Boolean(busyKey) || loadingWsFile}
                        onClick={() => void handleSaveWsFile()}
                        className="h-7 rounded-lg px-2.5 text-[11px] bg-indigo-600 hover:bg-indigo-500 text-white cursor-pointer"
                      >
                        <Save className="mr-1 h-3 w-3" />
                        保存
                      </Button>
                    )}
                  </div>
                  {loadingWsFile ? (
                    <div className="flex items-center gap-2 py-6 text-xs text-slate-500">
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      <span>正在加载内容...</span>
                    </div>
                  ) : wsIsText ? (
                    <textarea
                      value={wsDraftContent}
                      readOnly={selectedWsPath.startsWith('inputs/')}
                      onChange={(e) => setWsDraftContent(e.target.value)}
                      rows={8}
                      className="w-full rounded-lg border border-slate-200 bg-white p-2.5 font-mono text-[11px] leading-relaxed text-slate-800 focus-visible:border-indigo-500 focus-visible:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
                    />
                  ) : (
                    <p className="py-3 text-xs text-slate-500">{wsDraftContent}</p>
                  )}
                </div>
              )}
            </div>
          ) : tab === 'branches' ? (
            branches.length === 0 ? (
              <p className="py-8 text-center text-xs text-slate-400 dark:text-slate-500">
                当前尚无会话分支；在任意助手消息底部点击分叉图标即可无损创建分支。
              </p>
            ) : (
              branches.map((branch) => (
                <div
                  key={branch.branch_id}
                  className={`rounded-xl border p-3.5 space-y-2 ${
                    branch.is_active
                      ? 'border-emerald-300 bg-emerald-50/40 dark:border-emerald-800 dark:bg-emerald-950/20'
                      : 'border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/60'
                  }`}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2 min-w-0">
                      <span className="truncate text-xs font-semibold text-slate-900 dark:text-slate-100">
                        {branch.name}
                      </span>
                      {branch.is_active && (
                        <span className="rounded-md bg-emerald-100 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-700 dark:bg-emerald-900/60 dark:text-emerald-300">
                          当前
                        </span>
                      )}
                      <span className="text-[10px] text-slate-500 dark:text-slate-400">
                        {branch.message_count} 条消息
                      </span>
                    </div>
                    <span className="font-mono text-[10px] text-slate-400">
                      {formatTs(branch.updated_at)}
                    </span>
                  </div>

                  <div className="flex flex-wrap items-center gap-3 text-[10px] text-slate-500 dark:text-slate-400 font-mono">
                    {branch.fork_message_id && <span>分叉点: {branch.fork_message_id.slice(0, 16)}</span>}
                    {branch.workspace_tree_id && <span>工作区树: {branch.workspace_tree_id.slice(0, 8)}</span>}
                  </div>

                  {!branch.is_active && (
                    <div className="flex flex-wrap items-center gap-2 pt-1">
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={Boolean(busyKey)}
                        onClick={() => void handleSwitchBranch(branch, false)}
                        className="h-7 rounded-lg px-2.5 text-[11px] cursor-pointer"
                      >
                        切换
                      </Button>
                      {branch.workspace_tree_id && (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={Boolean(busyKey)}
                          onClick={() => void handleSwitchBranch(branch, true)}
                          className="h-7 rounded-lg px-2.5 text-[11px] cursor-pointer"
                        >
                          <RotateCcw className="mr-1 h-3 w-3" />
                          切换并恢复文件
                        </Button>
                      )}
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        disabled={Boolean(busyKey)}
                        onClick={() => void handleDeleteBranch(branch)}
                        className="h-7 rounded-lg px-2 text-[11px] text-rose-600 hover:bg-rose-50 dark:text-rose-400 dark:hover:bg-rose-950/40 cursor-pointer"
                      >
                        <Trash2 className="mr-1 h-3 w-3" />
                        删除
                      </Button>
                    </div>
                  )}
                </div>
              ))
            )
          ) : (
            <>
              <div className="flex flex-wrap items-center gap-2 pb-1">
                <input
                  type="text"
                  value={snapshotLabel}
                  onChange={(e) => setSnapshotLabel(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault()
                      void handleCreateSnapshot()
                    }
                  }}
                  placeholder="快照备注（可选，例如：生成报告前）"
                  className="h-9 flex-1 min-w-[180px] rounded-xl border border-slate-200 bg-white px-3 text-xs text-slate-900 placeholder:text-slate-400 focus-visible:border-indigo-500 focus-visible:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                />
                <Button
                  type="button"
                  size="sm"
                  disabled={Boolean(busyKey)}
                  onClick={() => void handleCreateSnapshot()}
                  className="h-9 rounded-xl px-3 text-xs bg-indigo-600 hover:bg-indigo-500 text-white cursor-pointer"
                >
                  {busyKey === 'create_snapshot' ? (
                    <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Camera className="mr-1.5 h-3.5 w-3.5" />
                  )}
                  拍摄快照
                </Button>
              </div>

              {snapshots.length === 0 ? (
                <p className="py-8 text-center text-xs text-slate-400 dark:text-slate-500">
                  暂无工作区快照；发生文件修改步骤时会自动记录，也可点击上方按钮手动拍摄。
                </p>
              ) : (
                snapshots.map((snap) => {
                  const diff = diffMap[snap.snapshot_id]
                  const isExpanded = expandedDiffId === snap.snapshot_id
                  const changedCount = snap.summary?.changed_files ?? 0
                  return (
                    <div
                      key={snap.snapshot_id}
                      className="rounded-xl border border-slate-200 bg-white p-3.5 space-y-2 dark:border-slate-800 dark:bg-slate-900/60"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-2 min-w-0">
                          <span className="rounded-md bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                            {SNAPSHOT_KIND_LABELS[snap.kind] || snap.kind}
                          </span>
                          <span className="truncate text-xs font-semibold text-slate-900 dark:text-slate-100">
                            {snap.label || snap.snapshot_id}
                          </span>
                        </div>
                        <span className="font-mono text-[10px] text-slate-400">
                          {formatTs(snap.created_at)}
                        </span>
                      </div>

                      <div className="flex flex-wrap items-center gap-3 font-mono text-[10px] text-slate-500 dark:text-slate-400">
                        <span>tree: {snap.tree_id.slice(0, 8)}</span>
                        <span>变更文件: {changedCount}</span>
                      </div>

                      <div className="flex flex-wrap items-center gap-2 pt-0.5">
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={loadingDiffId === snap.snapshot_id}
                          onClick={() => void handleToggleDiff(snap.snapshot_id)}
                          className="h-7 rounded-lg px-2.5 text-[11px] cursor-pointer"
                        >
                          {loadingDiffId === snap.snapshot_id ? (
                            <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                          ) : (
                            <FileDiff className="mr-1 h-3 w-3" />
                          )}
                          {isExpanded ? '收起 Diff' : '查看 Diff'}
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={Boolean(busyKey)}
                          onClick={() => void handleRevertSnapshot(snap)}
                          className="h-7 rounded-lg px-2.5 text-[11px] text-amber-700 border-amber-200 hover:bg-amber-50 dark:text-amber-300 dark:border-amber-800 dark:hover:bg-amber-950/40 cursor-pointer"
                        >
                          <RotateCcw className="mr-1 h-3 w-3" />
                          回退到此快照
                        </Button>
                      </div>

                      {isExpanded && diff && (
                        <div className="mt-2 rounded-lg border border-slate-200 bg-slate-50 p-2.5 space-y-2 dark:border-slate-800 dark:bg-slate-950">
                          {!diff.changed ? (
                            <p className="text-[11px] text-slate-500">当前工作区与该快照完全一致。</p>
                          ) : (
                            <>
                              <div className="flex flex-wrap gap-1.5 font-mono text-[10px]">
                                {diff.files.map((file) => (
                                  <span
                                    key={file.path}
                                    className="rounded border border-slate-200 bg-white px-1.5 py-0.5 text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300"
                                  >
                                    {file.status} {file.path} (+{file.added}/-{file.deleted})
                                  </span>
                                ))}
                              </div>
                              {diff.patch && (
                                <pre className="max-h-56 overflow-auto whitespace-pre-wrap break-all rounded bg-white p-2 font-mono text-[10px] leading-relaxed text-slate-700 dark:bg-slate-900 dark:text-slate-300">
                                  {diff.patch}
                                  {diff.truncated ? '\n... [差异内容过长已截断]' : ''}
                                </pre>
                              )}
                            </>
                          )}
                        </div>
                      )}
                    </div>
                  )
                })
              )}
            </>
          )}
        </div>
      </div>
    </div>,
    document.body,
  )
}
