import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  ChevronDown,
  ChevronRight,
  ChevronsDownUp,
  ChevronsUpDown,
  Folder,
  FolderOpen,
  Search,
  ShieldAlert,
  X,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  buildOpenApiEndpointTree,
  collectAllTreeKeys,
  collectNodeApiIds,
  filterOpenApiEndpoints,
  getBodyModeTag,
  OpenApiAccessLevel,
  OpenApiTreeEndpoint,
  OpenApiTreeGroupBy,
  OpenApiTreeNode,
} from '@/lib/openapi-tree'

const METHOD_BADGE: Record<string, string> = {
  GET: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/50 dark:text-emerald-300 dark:border-emerald-800',
  POST: 'bg-blue-50 text-blue-700 border-blue-200 dark:bg-blue-950/50 dark:text-blue-300 dark:border-blue-800',
  PUT: 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/50 dark:text-amber-300 dark:border-amber-800',
  PATCH: 'bg-violet-50 text-violet-700 border-violet-200 dark:bg-violet-950/50 dark:text-violet-300 dark:border-violet-800',
  DELETE: 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/50 dark:text-rose-300 dark:border-rose-800',
  HEAD: 'bg-slate-100 text-slate-600 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700',
  OPTIONS: 'bg-slate-100 text-slate-600 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700',
}

const RISK_LABEL: Record<OpenApiAccessLevel, { text: string; cls: string }> = {
  read: {
    text: '只读',
    cls: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-800',
  },
  write: {
    text: '写操作',
    cls: 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/40 dark:text-amber-300 dark:border-amber-800',
  },
  high_risk: {
    text: '高危审批',
    cls: 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/40 dark:text-rose-300 dark:border-rose-800',
  },
}

interface IndeterminateCheckboxProps {
  checked: boolean
  indeterminate: boolean
  onChange: () => void
  ariaLabel: string
}

const IndeterminateCheckbox: React.FC<IndeterminateCheckboxProps> = ({
  checked,
  indeterminate,
  onChange,
  ariaLabel,
}) => {
  const ref = useRef<HTMLInputElement>(null)
  useEffect(() => {
    if (ref.current) {
      ref.current.indeterminate = indeterminate
    }
  }, [indeterminate])
  return (
    <input
      ref={ref}
      type="checkbox"
      checked={checked}
      aria-label={ariaLabel}
      onChange={onChange}
      onClick={(e) => e.stopPropagation()}
      className="h-3.5 w-3.5 rounded border-slate-300 text-purple-600 focus:ring-purple-500 cursor-pointer shrink-0"
    />
  )
}

interface TreeBranchProps {
  node: OpenApiTreeNode
  mode: 'preview' | 'manage'
  openKeys: Record<string, boolean>
  forceOpen: boolean
  selectedIds: Set<string>
  busyApiIds: Set<string>
  onToggleNode: (key: string) => void
  onToggleSelectMany: (apiIds: string[], select: boolean) => void
  onToggleSelectOne: (apiId: string) => void
  onChangeEndpointRisk?: (apiId: string, level: OpenApiAccessLevel) => void
}

const TreeBranch: React.FC<TreeBranchProps> = ({
  node,
  mode,
  openKeys,
  forceOpen,
  selectedIds,
  busyApiIds,
  onToggleNode,
  onToggleSelectMany,
  onToggleSelectOne,
  onChangeEndpointRisk,
}) => {
  const isOpen = forceOpen || Boolean(openKeys[node.pathKey])
  const nodeApiIds = useMemo(() => collectNodeApiIds(node), [node])
  const selectedInNode = useMemo(
    () => nodeApiIds.reduce((cnt, id) => (selectedIds.has(id) ? cnt + 1 : cnt), 0),
    [nodeApiIds, selectedIds]
  )
  const allSelected = nodeApiIds.length > 0 && selectedInNode === nodeApiIds.length
  const someSelected = selectedInNode > 0 && selectedInNode < nodeApiIds.length

  const indentPx = (node.level - 1) * 14

  return (
    <div className={node.level === 1 ? 'border-b border-slate-100 dark:border-slate-800 last:border-b-0' : ''}>
      <div
        role="button"
        tabIndex={0}
        onClick={() => onToggleNode(node.pathKey)}
        onKeyDown={(e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault()
            onToggleNode(node.pathKey)
          }
        }}
        style={{ paddingLeft: `${10 + indentPx}px` }}
        className={`flex items-center justify-between gap-2 pr-3 py-2 text-xs select-none cursor-pointer transition-colors ${
          node.level === 1
            ? 'bg-slate-50/90 dark:bg-slate-900/80 hover:bg-slate-100/80 dark:hover:bg-slate-800/70'
            : 'bg-slate-50/40 dark:bg-slate-900/40 hover:bg-slate-100/60 dark:hover:bg-slate-800/50'
        }`}
      >
        <div className="flex items-center gap-1.5 min-w-0">
          {mode === 'manage' && (
            <IndeterminateCheckbox
              checked={allSelected}
              indeterminate={someSelected}
              ariaLabel={`选择分组 ${node.name} 下的全部接口`}
              onChange={() => onToggleSelectMany(nodeApiIds, !allSelected)}
            />
          )}
          <span className="text-slate-400 dark:text-slate-500 shrink-0">
            {isOpen ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
          </span>
          {isOpen ? (
            <FolderOpen className="h-3.5 w-3.5 text-amber-500 shrink-0" />
          ) : (
            <Folder className="h-3.5 w-3.5 text-slate-400 dark:text-slate-500 shrink-0" />
          )}
          <span className="font-semibold text-slate-800 dark:text-slate-200 truncate">
            {node.name}
          </span>
        </div>

        <div className="flex items-center gap-1.5 shrink-0 tabular-nums">
          {node.riskCounts.high_risk > 0 && (
            <span className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded border text-[10px] font-medium bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/40 dark:text-rose-300 dark:border-rose-800">
              <ShieldAlert className="h-2.5 w-2.5" />
              {node.riskCounts.high_risk}
            </span>
          )}
          <span className="font-mono text-[10px] text-slate-500 dark:text-slate-400 bg-white dark:bg-slate-800 px-1.5 py-0.5 rounded border border-slate-200 dark:border-slate-700">
            {node.totalCount}
          </span>
        </div>
      </div>

      {isOpen && (
        <div className="divide-y divide-slate-100/80 dark:divide-slate-800/70">
          {node.endpoints.map((ep) => {
            const method = (ep.http_method || 'GET').toUpperCase()
            const risk = RISK_LABEL[ep.access_level] || RISK_LABEL.write
            const bodyTag = getBodyModeTag(ep)
            const isSelected = selectedIds.has(ep.api_id)
            const isBusy = busyApiIds.has(ep.api_id)

            return (
              <div
                key={ep.api_id}
                style={{ paddingLeft: `${26 + indentPx}px` }}
                className={`flex items-center justify-between gap-2 pr-3 py-1.5 text-xs transition-colors ${
                  isSelected
                    ? 'bg-purple-50/60 dark:bg-purple-950/25'
                    : 'bg-white dark:bg-slate-950/30 hover:bg-slate-50/80 dark:hover:bg-slate-800/40'
                }`}
              >
                <div className="flex items-center gap-2 min-w-0 flex-1">
                  {mode === 'manage' && (
                    <input
                      type="checkbox"
                      checked={isSelected}
                      aria-label={`选择接口 ${ep.http_method} ${ep.path_template}`}
                      onChange={() => onToggleSelectOne(ep.api_id)}
                      className="h-3.5 w-3.5 rounded border-slate-300 text-purple-600 focus:ring-purple-500 cursor-pointer shrink-0"
                    />
                  )}
                  <span
                    className={`px-1.5 py-0.5 rounded border text-[10px] font-mono font-bold shrink-0 ${
                      METHOD_BADGE[method] || 'bg-slate-100 text-slate-700 border-slate-200'
                    }`}
                  >
                    {method}
                  </span>
                  <span
                    title={ep.path_template}
                    className="font-mono text-slate-800 dark:text-slate-200 truncate"
                  >
                    {ep.path_template}
                  </span>
                  {bodyTag && (
                    <span className="px-1.5 py-0.2 rounded text-[9px] font-mono font-semibold bg-indigo-50 text-indigo-700 border border-indigo-200 dark:bg-indigo-950/50 dark:text-indigo-300 dark:border-indigo-800 shrink-0">
                      {bodyTag}
                    </span>
                  )}
                  <span
                    title={ep.name}
                    className="text-slate-400 dark:text-slate-500 truncate hidden md:inline"
                  >
                    {ep.name}
                  </span>
                </div>

                {mode === 'manage' && onChangeEndpointRisk ? (
                  <select
                    value={ep.access_level}
                    disabled={isBusy}
                    onChange={(e) =>
                      onChangeEndpointRisk(ep.api_id, e.target.value as OpenApiAccessLevel)
                    }
                    className={`h-7 rounded border px-1.5 text-[11px] shrink-0 bg-white dark:bg-slate-900 disabled:opacity-50 ${
                      ep.access_level === 'high_risk'
                        ? 'border-rose-300 text-rose-700 dark:border-rose-800 dark:text-rose-300'
                        : ep.access_level === 'read'
                        ? 'border-emerald-300 text-emerald-700 dark:border-emerald-800 dark:text-emerald-300'
                        : 'border-slate-200 text-slate-700 dark:border-slate-700 dark:text-slate-200'
                    }`}
                  >
                    <option value="read">只读</option>
                    <option value="write">写操作</option>
                    <option value="high_risk">高危审批</option>
                  </select>
                ) : (
                  <Badge variant="outline" className={`text-[10px] shrink-0 ${risk.cls}`}>
                    {risk.text}
                  </Badge>
                )}
              </div>
            )
          })}

          {node.subNodes.map((child) => (
            <TreeBranch
              key={child.pathKey}
              node={child}
              mode={mode}
              openKeys={openKeys}
              forceOpen={forceOpen}
              selectedIds={selectedIds}
              busyApiIds={busyApiIds}
              onToggleNode={onToggleNode}
              onToggleSelectMany={onToggleSelectMany}
              onToggleSelectOne={onToggleSelectOne}
              onChangeEndpointRisk={onChangeEndpointRisk}
            />
          ))}
        </div>
      )}
    </div>
  )
}

export interface OpenApiEndpointTreeProps {
  endpoints: OpenApiTreeEndpoint[]
  mode: 'preview' | 'manage'
  maxHeightClass?: string
  isBatchUpdating?: boolean
  onChangeEndpointRisk?: (apiId: string, level: OpenApiAccessLevel) => Promise<void> | void
  onBatchChangeRisk?: (apiIds: string[], level: OpenApiAccessLevel) => Promise<void> | void
}

export const OpenApiEndpointTree: React.FC<OpenApiEndpointTreeProps> = ({
  endpoints,
  mode,
  maxHeightClass = 'max-h-80',
  isBatchUpdating = false,
  onChangeEndpointRisk,
  onBatchChangeRisk,
}) => {
  const [query, setQuery] = useState('')
  const [methodFilter, setMethodFilter] = useState('ALL')
  const [riskFilter, setRiskFilter] = useState('ALL')
  const [groupBy, setGroupBy] = useState<OpenApiTreeGroupBy>('tag')
  const [openKeys, setOpenKeys] = useState<Record<string, boolean>>({})
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set())
  const [batchTargetLevel, setBatchTargetLevel] = useState<OpenApiAccessLevel>('high_risk')
  const [busyApiIds, setBusyApiIds] = useState<Set<string>>(new Set())

  const availableMethods = useMemo(() => {
    const set = new Set<string>()
    for (const ep of endpoints) {
      set.add((ep.http_method || 'GET').toUpperCase())
    }
    return ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'].filter((m) => set.has(m))
  }, [endpoints])

  const filteredEndpoints = useMemo(
    () => filterOpenApiEndpoints(endpoints, { query, method: methodFilter, risk: riskFilter }),
    [endpoints, query, methodFilter, riskFilter]
  )

  const treeNodes = useMemo(
    () => buildOpenApiEndpointTree(filteredEndpoints, groupBy),
    [filteredEndpoints, groupBy]
  )

  const allKeys = useMemo(() => collectAllTreeKeys(treeNodes), [treeNodes])

  // Expand all top-level groups by default when endpoints or groupBy change (up to 12 groups)
  useEffect(() => {
    const initial: Record<string, boolean> = {}
    if (treeNodes.length <= 12) {
      for (const n of treeNodes) {
        initial[n.pathKey] = true
      }
    } else if (treeNodes.length > 0) {
      initial[treeNodes[0].pathKey] = true
    }
    setOpenKeys(initial)
  }, [groupBy, endpoints.length])

  // Drop selections that no longer exist
  useEffect(() => {
    const valid = new Set(endpoints.map((ep) => ep.api_id))
    setSelectedIds((prev) => {
      if (prev.size === 0) return prev
      const next = new Set<string>()
      prev.forEach((id) => {
        if (valid.has(id)) next.add(id)
      })
      return next.size === prev.size ? prev : next
    })
  }, [endpoints])

  const hasActiveFilter = Boolean(query.trim()) || methodFilter !== 'ALL' || riskFilter !== 'ALL'
  const isAllExpanded = allKeys.length > 0 && allKeys.every((k) => Boolean(openKeys[k]))

  const handleToggleAll = () => {
    if (isAllExpanded) {
      setOpenKeys({})
    } else {
      const next: Record<string, boolean> = {}
      for (const k of allKeys) next[k] = true
      setOpenKeys(next)
    }
  }

  const handleToggleNode = (key: string) => {
    setOpenKeys((prev) => ({ ...prev, [key]: !prev[key] }))
  }

  const handleToggleSelectOne = (apiId: string) => {
    setSelectedIds((prev) => {
      const next = new Set(prev)
      if (next.has(apiId)) next.delete(apiId)
      else next.add(apiId)
      return next
    })
  }

  const handleToggleSelectMany = (apiIds: string[], select: boolean) => {
    setSelectedIds((prev) => {
      const next = new Set(prev)
      for (const id of apiIds) {
        if (select) next.add(id)
        else next.delete(id)
      }
      return next
    })
  }

  const handleSingleRiskChange = async (apiId: string, level: OpenApiAccessLevel) => {
    if (!onChangeEndpointRisk) return
    setBusyApiIds((prev) => new Set(prev).add(apiId))
    try {
      await onChangeEndpointRisk(apiId, level)
    } finally {
      setBusyApiIds((prev) => {
        const next = new Set(prev)
        next.delete(apiId)
        return next
      })
    }
  }

  const handleApplyBatch = async () => {
    if (!onBatchChangeRisk || selectedIds.size === 0) return
    const ids = Array.from(selectedIds)
    await onBatchChangeRisk(ids, batchTargetLevel)
    setSelectedIds(new Set())
  }

  const filteredIds = useMemo(() => filteredEndpoints.map((ep) => ep.api_id), [filteredEndpoints])
  const allFilteredSelected =
    filteredIds.length > 0 && filteredIds.every((id) => selectedIds.has(id))

  return (
    <div className="space-y-2">
      {/* Compact filter & tree controls toolbar */}
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative flex-1 min-w-[180px]">
          <Search className="absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-400 pointer-events-none" />
          <Input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="搜索路径、接口名称、Tag..."
            className="h-8 pl-8 pr-7 text-xs bg-white dark:bg-slate-900"
          />
          {query && (
            <button
              type="button"
              onClick={() => setQuery('')}
              className="absolute right-2 top-2 text-slate-400 hover:text-slate-600 cursor-pointer"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          )}
        </div>

        <select
          value={methodFilter}
          onChange={(e) => setMethodFilter(e.target.value)}
          aria-label="按 HTTP 方法筛选"
          className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs"
        >
          <option value="ALL">全部方法</option>
          {availableMethods.map((m) => (
            <option key={m} value={m}>
              {m}
            </option>
          ))}
        </select>

        <select
          value={riskFilter}
          onChange={(e) => setRiskFilter(e.target.value)}
          aria-label="按风控级别筛选"
          className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs"
        >
          <option value="ALL">全部风控</option>
          <option value="read">只读</option>
          <option value="write">写操作</option>
          <option value="high_risk">高危审批</option>
        </select>

        <select
          value={groupBy}
          onChange={(e) => setGroupBy(e.target.value as OpenApiTreeGroupBy)}
          aria-label="树分组维度"
          className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs"
        >
          <option value="tag">按 Tag 树分组</option>
          <option value="path">按路径前缀分组</option>
        </select>

        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={handleToggleAll}
          className="h-8 px-2.5 text-xs gap-1 shrink-0"
        >
          {isAllExpanded ? (
            <>
              <ChevronsDownUp className="h-3.5 w-3.5" />
              收起
            </>
          ) : (
            <>
              <ChevronsUpDown className="h-3.5 w-3.5" />
              展开
            </>
          )}
        </Button>
      </div>

      {/* Batch action bar in manage mode */}
      {mode === 'manage' && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-900/60 px-3 py-1.5 text-xs">
          <div className="flex items-center gap-2.5 tabular-nums">
            <label className="inline-flex items-center gap-1.5 cursor-pointer text-slate-600 dark:text-slate-300">
              <input
                type="checkbox"
                checked={allFilteredSelected}
                onChange={() => handleToggleSelectMany(filteredIds, !allFilteredSelected)}
                className="h-3.5 w-3.5 rounded border-slate-300 text-purple-600 cursor-pointer"
              />
              <span>全选当前 ({filteredEndpoints.length})</span>
            </label>
            <span className="text-slate-400">|</span>
            <span className="text-slate-500 dark:text-slate-400">
              共 {treeNodes.length} 个分组 · 已选{' '}
              <strong className="text-purple-700 dark:text-purple-300">{selectedIds.size}</strong> 项
            </span>
          </div>

          {selectedIds.size > 0 && onBatchChangeRisk && (
            <div className="flex items-center gap-1.5 flex-wrap">
              <select
                value={batchTargetLevel}
                onChange={(e) => setBatchTargetLevel(e.target.value as OpenApiAccessLevel)}
                className="h-7 rounded border border-purple-300 dark:border-purple-800 bg-white dark:bg-slate-900 px-2 text-[11px]"
              >
                <option value="read">批量设为：只读</option>
                <option value="write">批量设为：写操作</option>
                <option value="high_risk">批量设为：高危审批</option>
              </select>
              <Button
                type="button"
                size="sm"
                disabled={isBatchUpdating}
                onClick={() => void handleApplyBatch()}
                className="h-7 px-2.5 text-[11px] bg-purple-600 hover:bg-purple-700 text-white"
              >
                {isBatchUpdating ? '应用中...' : `应用到 ${selectedIds.size} 项`}
              </Button>
              <button
                type="button"
                onClick={() => setSelectedIds(new Set())}
                className="text-[11px] text-slate-500 hover:text-slate-800 dark:hover:text-slate-200 px-1 cursor-pointer"
              >
                取消
              </button>
            </div>
          )}
        </div>
      )}

      {/* Preview summary strip */}
      {mode === 'preview' && (
        <div className="flex items-center justify-between text-[11px] text-slate-500 dark:text-slate-400 px-0.5 tabular-nums">
          <span>
            共 {treeNodes.length} 个分组，显示 {filteredEndpoints.length} / {endpoints.length} 个接口
          </span>
          {hasActiveFilter && (
            <button
              type="button"
              onClick={() => {
                setQuery('')
                setMethodFilter('ALL')
                setRiskFilter('ALL')
              }}
              className="text-purple-600 dark:text-purple-400 hover:underline cursor-pointer"
            >
              重置筛选
            </button>
          )}
        </div>
      )}

      {/* Collapsible tree viewport */}
      <div
        className={`${maxHeightClass} overflow-y-auto rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-950/30`}
      >
        {treeNodes.length === 0 ? (
          <div className="py-8 px-4 text-center text-xs text-slate-400">
            {endpoints.length === 0 ? '该服务暂无解析到的接口。' : '未匹配到符合筛选条件的接口。'}
          </div>
        ) : (
          treeNodes.map((node) => (
            <TreeBranch
              key={node.pathKey}
              node={node}
              mode={mode}
              openKeys={openKeys}
              forceOpen={hasActiveFilter}
              selectedIds={selectedIds}
              busyApiIds={busyApiIds}
              onToggleNode={handleToggleNode}
              onToggleSelectMany={handleToggleSelectMany}
              onToggleSelectOne={handleToggleSelectOne}
              onChangeEndpointRisk={mode === 'manage' ? handleSingleRiskChange : undefined}
            />
          ))
        )}
      </div>
    </div>
  )
}
