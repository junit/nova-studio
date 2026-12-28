import React, { useEffect, useState } from 'react'
import { ChevronDown, ChevronRight, RotateCcw, ShieldOff, Sparkles, Trash2 } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import type { MemoryConsolidationHistoryItem, MemoryConsolidationReport } from '../types'
import { MemoryItem, MemoryTombstoneItem } from './types'

interface AgentMemoryTabProps {
  memories: MemoryItem[]
  onDeleteMemory: (key: string) => void
  onBatchDeleteMemories?: (keys: string[]) => Promise<boolean> | void
  onConsolidateMemories?: (dryRun: boolean) => Promise<MemoryConsolidationReport | null>
  latestUndoableConsolidation?: MemoryConsolidationHistoryItem | null
  onUndoConsolidation?: (historyId: string) => Promise<boolean> | void
  tombstones?: MemoryTombstoneItem[]
  onClearTombstone?: (key: string) => Promise<boolean> | void
}

function formatTombstoneTime(ts: number): string {
  if (!ts) return '-'
  try {
    return new Date(ts * 1000).toLocaleString()
  } catch {
    return '-'
  }
}

export const AgentMemoryTab: React.FC<AgentMemoryTabProps> = ({
  memories,
  onDeleteMemory,
  onBatchDeleteMemories,
  onConsolidateMemories,
  latestUndoableConsolidation = null,
  onUndoConsolidation,
  tombstones = [],
  onClearTombstone,
}) => {
  const [selectedKeys, setSelectedKeys] = useState<string[]>([])
  const [isBatchDeleting, setIsBatchDeleting] = useState(false)
  const [isConsolidating, setIsConsolidating] = useState(false)
  const [isUndoing, setIsUndoing] = useState(false)
  const [consolidationPreview, setConsolidationPreview] = useState<MemoryConsolidationReport | null>(null)
  const [showTombstones, setShowTombstones] = useState(false)
  const [clearingTombstoneKey, setClearingTombstoneKey] = useState<string | null>(null)

  useEffect(() => {
    const valid = new Set((memories || []).map((m) => m.key))
    setSelectedKeys((prev) => prev.filter((k) => valid.has(k)))
    setConsolidationPreview(null)
  }, [memories])

  useEffect(() => {
    if (tombstones.length === 0) {
      setShowTombstones(false)
      setClearingTombstoneKey(null)
    }
  }, [tombstones.length])

  const allSelected = memories.length > 0 && selectedKeys.length === memories.length
  const toggleSelect = (key: string) => {
    setSelectedKeys((prev) =>
      prev.includes(key) ? prev.filter((item) => item !== key) : [...prev, key],
    )
  }

  const handleBatchDelete = async () => {
    if (!onBatchDeleteMemories || selectedKeys.length === 0) return
    setIsBatchDeleting(true)
    try {
      const ok = await onBatchDeleteMemories(selectedKeys)
      if (ok !== false) setSelectedKeys([])
    } finally {
      setIsBatchDeleting(false)
    }
  }

  const handlePreviewConsolidation = async () => {
    if (!onConsolidateMemories) return
    setIsConsolidating(true)
    try {
      const report = await onConsolidateMemories(true)
      if (report) setConsolidationPreview(report)
    } finally {
      setIsConsolidating(false)
    }
  }

  const handleApplyConsolidation = async () => {
    if (!onConsolidateMemories) return
    setIsConsolidating(true)
    try {
      const report = await onConsolidateMemories(false)
      if (report) setConsolidationPreview(null)
    } finally {
      setIsConsolidating(false)
    }
  }

  return (
    <div className="space-y-3">
      <div className="p-2.5 rounded-xl bg-indigo-50 dark:bg-indigo-950/40 border border-indigo-200 dark:border-indigo-800 text-[11px] text-indigo-800 dark:text-indigo-300 leading-relaxed">
        🧠 <strong>长期记忆</strong>：助手会在对话中自动记住常用信息（如群号、账号、常用环境与个人偏好），跨会话持续有效。
      </div>

      {(onBatchDeleteMemories || onConsolidateMemories || (latestUndoableConsolidation && onUndoConsolidation)) && (memories.length > 0 || Boolean(latestUndoableConsolidation)) && (
        <div className="flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-lg bg-slate-50 dark:bg-slate-950/60 border border-slate-200 dark:border-slate-800 text-[11px]">
          {onBatchDeleteMemories && memories.length > 0 ? (
            <label className="inline-flex items-center gap-1.5 cursor-pointer select-none text-slate-600 dark:text-slate-400">
              <input
                type="checkbox"
                checked={allSelected}
                onChange={() => setSelectedKeys(allSelected ? [] : memories.map((m) => m.key))}
                className="rounded border-slate-300"
              />
              <span>全选 ({memories.length})</span>
            </label>
          ) : (
            <span className="text-slate-500 dark:text-slate-400">共 {memories.length} 条记忆</span>
          )}
          <div className="flex items-center gap-1.5 flex-wrap justify-end">
            {latestUndoableConsolidation && onUndoConsolidation && (
              <Button
                size="sm"
                variant="outline"
                disabled={isUndoing || isConsolidating}
                onClick={async () => {
                  setIsUndoing(true)
                  try {
                    await onUndoConsolidation(latestUndoableConsolidation.history_id)
                  } finally {
                    setIsUndoing(false)
                  }
                }}
                className="h-6 px-2 text-[10px] gap-1 text-amber-700 dark:text-amber-300 border-amber-200 hover:bg-amber-50 dark:border-amber-800 dark:hover:bg-amber-950/40 cursor-pointer"
                title="恢复上次整理前移除或合并的记忆条目"
              >
                <RotateCcw className="h-2.5 w-2.5" />
                <span>{isUndoing ? '撤销中...' : '撤销上次整理'}</span>
              </Button>
            )}
            {onConsolidateMemories && memories.length >= 2 && (
              <Button
                size="sm"
                variant="outline"
                disabled={isConsolidating}
                onClick={() => void handlePreviewConsolidation()}
                className="h-6 px-2 text-[10px] gap-1 text-blue-600 dark:text-blue-400 border-blue-200 hover:bg-blue-50 dark:border-blue-800 dark:hover:bg-blue-950/40 cursor-pointer"
                title="智能整理预览（去重 / 清理过期 / 合并相似）"
              >
                <Sparkles className="h-2.5 w-2.5" />
                <span>{isConsolidating ? '整理中...' : '一键整理'}</span>
              </Button>
            )}
            {selectedKeys.length > 0 && onBatchDeleteMemories && (
              <Button
                size="sm"
                variant="outline"
                disabled={isBatchDeleting}
                onClick={() => void handleBatchDelete()}
                className="h-6 px-2 text-[10px] gap-1 text-rose-600 border-rose-200 hover:bg-rose-50 dark:border-rose-800 dark:hover:bg-rose-950/40 cursor-pointer"
              >
                <Trash2 className="h-2.5 w-2.5" />
                <span>批量删除 ({selectedKeys.length})</span>
              </Button>
            )}
          </div>
        </div>
      )}

      {consolidationPreview && (
        <div className="p-3 rounded-xl border border-blue-200 dark:border-blue-800/80 bg-blue-50/70 dark:bg-blue-950/35 text-[11px] space-y-2">
          {consolidationPreview.deleted_keys.length === 0 && consolidationPreview.updated_keys.length === 0 ? (
            <div className="flex items-center justify-between gap-2">
              <span className="text-slate-700 dark:text-slate-200">当前记忆库很干净，没有重复或过期条目。</span>
              <Button
                size="sm"
                variant="ghost"
                onClick={() => setConsolidationPreview(null)}
                className="h-6 px-2 text-[10px] cursor-pointer"
              >
                收起
              </Button>
            </div>
          ) : (
            <>
              <div className="space-y-1 text-slate-700 dark:text-slate-200">
                <div className="font-medium">
                  整理预览：{consolidationPreview.before_count} → {consolidationPreview.after_count} 条
                </div>
                <div className="text-[10px] text-slate-600 dark:text-slate-300 flex flex-wrap gap-x-2 gap-y-0.5">
                  {consolidationPreview.l1_deduped > 0 && <span>精确去重 {consolidationPreview.l1_deduped}</span>}
                  {consolidationPreview.l1_expired > 0 && <span>过期清理 {consolidationPreview.l1_expired}</span>}
                  {consolidationPreview.l2_clustered > 0 && <span>相似聚类 {consolidationPreview.l2_clustered}</span>}
                  {consolidationPreview.l3_merged > 0 && <span>智能合并 {consolidationPreview.l3_merged}</span>}
                </div>
                {consolidationPreview.deleted_keys.length > 0 && (
                  <div className="text-[10px] text-slate-500 dark:text-slate-400 font-mono break-all">
                    将移除：{consolidationPreview.deleted_keys.slice(0, 6).join(', ')}
                    {consolidationPreview.deleted_keys.length > 6 ? ` 等 ${consolidationPreview.deleted_keys.length} 项` : ''}
                  </div>
                )}
              </div>
              <div className="flex items-center justify-end gap-1.5">
                <Button
                  size="sm"
                  variant="outline"
                  disabled={isConsolidating}
                  onClick={() => setConsolidationPreview(null)}
                  className="h-6 px-2 text-[10px] cursor-pointer"
                >
                  取消
                </Button>
                <Button
                  size="sm"
                  disabled={isConsolidating}
                  onClick={() => void handleApplyConsolidation()}
                  className="h-6 px-2.5 text-[10px] bg-blue-600 hover:bg-blue-700 text-white cursor-pointer"
                >
                  {isConsolidating ? '执行中...' : '确认整理'}
                </Button>
              </div>
            </>
          )}
        </div>
      )}

      {(!memories || memories.length === 0) ? (
        <div className="text-center py-8 text-slate-400 text-xs">
          暂无长期记忆。<br />
          在对话中告知特定群 ID 或参数，它会自主记下。
        </div>
      ) : (
        memories.map((m: MemoryItem) => (
          <div
            key={m.key}
            className="p-3 rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-2xs relative group"
          >
            <div className="flex items-center justify-between gap-1 mb-1">
              <div className="flex items-center gap-2 min-w-0">
                {onBatchDeleteMemories && (
                  <input
                    type="checkbox"
                    checked={selectedKeys.includes(m.key)}
                    onChange={() => toggleSelect(m.key)}
                    className="rounded border-slate-300 cursor-pointer"
                    aria-label={`选择记忆 ${m.key}`}
                  />
                )}
                <Badge variant="outline" className="font-mono text-[10px] text-indigo-600 border-indigo-200 dark:border-indigo-800">
                  {m.key}
                </Badge>
              </div>
              <button
                type="button"
                onClick={() => onDeleteMemory(m.key)}
                className="text-slate-400 hover:text-rose-500 p-0.5 rounded cursor-pointer opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 focus:opacity-100 transition-opacity"
                title="删除记忆"
              >
                <Trash2 className="h-3 w-3" />
              </button>
            </div>
            <p className="text-slate-700 dark:text-slate-300 text-[11px] leading-relaxed break-all">
              {m.content}
            </p>
            {m.updated_at && (
              <div className="text-[9px] text-slate-400 mt-1.5 font-mono">
                🕒 {m.updated_at.slice(0, 19).replace('T', ' ')}
              </div>
            )}
          </div>
        ))
      )}

      {tombstones.length > 0 && (
        <div className="pt-2 border-t border-slate-200 dark:border-slate-800 space-y-2">
          <button
            type="button"
            onClick={() => setShowTombstones((prev) => !prev)}
            className="w-full flex items-center justify-between gap-2 px-2.5 py-2 rounded-lg bg-slate-50 dark:bg-slate-950/60 border border-slate-200 dark:border-slate-800 hover:bg-slate-100/80 dark:hover:bg-slate-900 text-left transition-colors cursor-pointer"
          >
            <span className="inline-flex items-center gap-1.5 text-[11px] font-medium text-slate-700 dark:text-slate-300">
              {showTombstones ? (
                <ChevronDown className="h-3.5 w-3.5 text-slate-400" />
              ) : (
                <ChevronRight className="h-3.5 w-3.5 text-slate-400" />
              )}
              <ShieldOff className="h-3 w-3 text-amber-500" />
              已遗忘屏蔽 ({tombstones.length})
            </span>
            <span className="text-[10px] text-slate-400">
              {showTombstones ? '收起' : '展开查看 / 解封'}
            </span>
          </button>

          {showTombstones && (
            <div className="space-y-2">
              <p className="text-[10px] text-slate-500 dark:text-slate-400 px-1 leading-relaxed">
                手动删除的记忆会被屏蔽防自动重加，误删可点「解封」。
              </p>
              {tombstones.map((item) => {
                const isClearing = clearingTombstoneKey === item.memory_key
                return (
                  <div
                    key={item.memory_key}
                    className="p-2.5 rounded-xl border border-amber-200/70 dark:border-amber-900/60 bg-amber-50/40 dark:bg-amber-950/20 space-y-1.5"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <Badge
                        variant="outline"
                        className="font-mono text-[10px] text-amber-700 dark:text-amber-300 border-amber-200 dark:border-amber-800 truncate max-w-[180px]"
                        title={item.memory_key}
                      >
                        {item.memory_key}
                      </Badge>
                      {onClearTombstone && (
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={isClearing}
                          onClick={async () => {
                            setClearingTombstoneKey(item.memory_key)
                            try {
                              await onClearTombstone(item.memory_key)
                            } finally {
                              setClearingTombstoneKey(null)
                            }
                          }}
                          className="h-6 px-2 text-[10px] text-amber-700 dark:text-amber-300 border-amber-300 dark:border-amber-800 hover:bg-amber-100/70 dark:hover:bg-amber-900/40 cursor-pointer shrink-0"
                        >
                          {isClearing ? '解封中...' : '解封'}
                        </Button>
                      )}
                    </div>
                    <p className="text-[11px] text-slate-600 dark:text-slate-300 leading-relaxed break-all">
                      {item.content_preview}
                    </p>
                    <div className="text-[9px] text-slate-400 font-mono">
                      删除于 {formatTombstoneTime(item.deleted_at)}
                    </div>
                  </div>
                )
              })}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
