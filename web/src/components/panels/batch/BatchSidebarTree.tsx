import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  ChevronDown,
  ChevronRight,
  Folder,
  FolderOpen,
  Loader2,
  Sparkles,
} from 'lucide-react'
import { ApiSidebarShell } from '@/components/common/ApiSidebarShell'
import {
  ApiMeta,
  CloudService,
  getCleanApiName,
  normalizeApiTreeSegments,
  smartMatchApi,
} from '@/stores/apiStore'
import type { BatchPreset } from '@/stores/batchStore'
import {
  getApiHttpMethod,
  getMethodBadgeClasses,
  resolveProtocolCapabilities,
} from '@/lib/workbench-protocol'

interface BatchTreeNode {
  name: string
  pathKey: string
  subNodes: BatchTreeNode[]
  apis: ApiMeta[]
  totalCount: number
}

export type BatchSidebarFilter = 'all' | 'preset' | 'high_risk'

interface BatchSidebarTreeProps {
  service: CloudService | null
  apis: ApiMeta[]
  presets: BatchPreset[]
  isLoading: boolean
  selectedApiId: string | null
  onSelectApi: (api: ApiMeta) => void
  onCollapse: () => void
}

function buildBatchTree(apis: ApiMeta[], service: CloudService | null): BatchTreeNode[] {
  const roots: BatchTreeNode[] = []
  const getOrCreate = (list: BatchTreeNode[], name: string, parentPath: string[]) => {
    const existing = list.find((n) => n.name === name)
    if (existing) return existing
    const path = [...parentPath, name]
    const node: BatchTreeNode = {
      name,
      pathKey: path.join(':::'),
      subNodes: [],
      apis: [],
      totalCount: 0,
    }
    list.push(node)
    return node
  }

  for (const api of apis) {
    const segments = normalizeApiTreeSegments(api, service)
    if (segments.length === 0) {
      getOrCreate(roots, '常规', []).apis.push(api)
      continue
    }
    let currentList = roots
    let currentPath: string[] = []
    let targetNode: BatchTreeNode | null = null
    segments.forEach((seg) => {
      const node = getOrCreate(currentList, seg, currentPath)
      currentPath = [...currentPath, seg]
      currentList = node.subNodes
      targetNode = node
    })
    if (targetNode) (targetNode as BatchTreeNode).apis.push(api)
  }

  const calcTotal = (node: BatchTreeNode): number => {
    let sum = node.apis.length
    for (const sub of node.subNodes) sum += calcTotal(sub)
    node.totalCount = sum
    return sum
  }
  roots.forEach(calcTotal)
  return roots
}

function collectAllKeys(nodes: BatchTreeNode[]): Record<string, boolean> {
  const out: Record<string, boolean> = {}
  const walk = (n: BatchTreeNode) => {
    out[n.pathKey] = true
    n.subNodes.forEach(walk)
  }
  nodes.forEach(walk)
  return out
}

function getAncestorKeys(api: ApiMeta, service: CloudService | null): string[] {
  const segments = normalizeApiTreeSegments(api, service)
  const keys: string[] = []
  let acc: string[] = []
  for (const seg of segments) {
    acc = [...acc, seg]
    keys.push(acc.join(':::'))
  }
  return keys
}

export const BatchSidebarTree: React.FC<BatchSidebarTreeProps> = ({
  service,
  apis,
  presets,
  isLoading,
  selectedApiId,
  onSelectApi,
  onCollapse,
}) => {
  const [rawSearch, setRawSearch] = useState('')
  const [searchQuery, setSearchQuery] = useState('')
  const [activeFilter, setActiveFilter] = useState<BatchSidebarFilter>('all')
  const [openCategories, setOpenCategories] = useState<Record<string, boolean>>({})
  const activeItemRef = useRef<HTMLButtonElement | null>(null)

  const caps = useMemo(() => resolveProtocolCapabilities(null, service), [service])
  const usesPathSubtitle = Boolean(caps.supports_path_params || caps.supports_query_params)
  const presetApiIds = useMemo(() => new Set(presets.map((p) => p.api_id)), [presets])

  useEffect(() => {
    setActiveFilter('all')
    setRawSearch('')
    setSearchQuery('')
    setOpenCategories({})
  }, [service?.id])

  useEffect(() => {
    const timer = window.setTimeout(() => setSearchQuery(rawSearch), 150)
    return () => window.clearTimeout(timer)
  }, [rawSearch])

  const counts = useMemo(() => {
    let presetCount = 0
    let highRiskCount = 0
    for (const api of apis) {
      if (presetApiIds.has(api.api_id)) presetCount += 1
      if ((api.access_level || '').toLowerCase() === 'high_risk' || api.is_high_risk) {
        highRiskCount += 1
      }
    }
    return { total: apis.length, presetCount, highRiskCount }
  }, [apis, presetApiIds])

  const filteredApis = useMemo(() => {
    return apis.filter((api) => {
      if (activeFilter === 'preset' && !presetApiIds.has(api.api_id)) return false
      if (
        activeFilter === 'high_risk' &&
        (api.access_level || '').toLowerCase() !== 'high_risk' &&
        !api.is_high_risk
      ) {
        return false
      }
      if (searchQuery.trim() && !smartMatchApi(api, searchQuery)) return false
      return true
    })
  }, [apis, activeFilter, presetApiIds, searchQuery])

  const treeNodes = useMemo(() => buildBatchTree(filteredApis, service), [filteredApis, service])

  useEffect(() => {
    if (!selectedApiId) {
      if (treeNodes.length > 0) {
        setOpenCategories((prev) =>
          Object.keys(prev).length === 0 ? { [treeNodes[0].pathKey]: true } : prev
        )
      }
      return
    }
    const target = apis.find((a) => a.api_id === selectedApiId)
    if (!target) return
    const ancestors = getAncestorKeys(target, service)
    if (ancestors.length === 0) return
    setOpenCategories((prev) => {
      let changed = false
      const next = { ...prev }
      for (const key of ancestors) {
        if (!next[key]) {
          next[key] = true
          changed = true
        }
      }
      return changed ? next : prev
    })
  }, [selectedApiId, apis, service, treeNodes.length])

  const isAllExpanded = useMemo(() => {
    if (treeNodes.length === 0) return false
    const checkNode = (n: BatchTreeNode): boolean => {
      if (!openCategories[n.pathKey]) return false
      return n.subNodes.every(checkNode)
    }
    return treeNodes.every(checkNode)
  }, [treeNodes, openCategories])

  const handleToggleAll = () => {
    if (isAllExpanded) setOpenCategories({})
    else setOpenCategories(collectAllKeys(treeNodes))
  }

  const handleLocateActive = () => {
    if (!selectedApiId) return
    const target = apis.find((a) => a.api_id === selectedApiId)
    if (!target) return
    const ancestors = getAncestorKeys(target, service)
    setOpenCategories((prev) => {
      const next = { ...prev }
      ancestors.forEach((k) => {
        next[k] = true
      })
      return next
    })
    requestAnimationFrame(() => {
      activeItemRef.current?.scrollIntoView({ block: 'center', behavior: 'smooth' })
    })
  }

  const filterChips = useMemo(() => {
    const chips: Array<{ id: BatchSidebarFilter; label: string; count: number }> = [
      { id: 'all', label: '全部', count: counts.total },
    ]
    if (counts.presetCount > 0) {
      chips.push({ id: 'preset', label: '高频预设', count: counts.presetCount })
    }
    if (counts.highRiskCount > 0) {
      chips.push({ id: 'high_risk', label: '高危', count: counts.highRiskCount })
    }
    return chips
  }, [counts])

  const renderApiLeaf = (api: ApiMeta, depth: number) => {
    const isActive = api.api_id === selectedApiId
    const displayName = getCleanApiName(api.name, api.command, api.action)
    const httpMethod = getApiHttpMethod(api)
    const methodBadgeClass = isActive
      ? 'bg-blue-600 text-white border-blue-600 font-bold'
      : getMethodBadgeClasses(httpMethod, 'compact')
    const subtitle = usesPathSubtitle && api.path_template ? api.path_template : api.command
    const isHighRisk = (api.access_level || '').toLowerCase() === 'high_risk' || Boolean(api.is_high_risk)
    const hasPreset = presetApiIds.has(api.api_id)

    return (
      <button
        key={api.api_id}
        ref={isActive ? activeItemRef : undefined}
        type="button"
        onClick={() => onSelectApi(api)}
        style={{ paddingLeft: `${12 + depth * 12}px` }}
        className={`w-full text-left group relative flex items-center justify-between pr-2.5 py-1.5 cursor-pointer transition-colors border-l-2 ${
          isActive
            ? 'bg-blue-50/90 dark:bg-blue-950/45 text-slate-900 dark:text-blue-100 border-l-blue-500 font-semibold'
            : 'text-slate-700 dark:text-slate-300 hover:bg-slate-100/80 dark:hover:bg-slate-800/60 hover:text-slate-900 dark:hover:text-slate-100 border-l-transparent'
        }`}
      >
        <div className="min-w-0 flex-1 pr-1.5">
          <div className="flex items-center gap-1.5">
            <span
              className={`font-mono text-[9px] font-semibold px-1 py-0.2 rounded shrink-0 border leading-tight ${methodBadgeClass}`}
            >
              {httpMethod}
            </span>
            <span className="text-xs truncate leading-snug">{displayName}</span>
          </div>
          <p
            title={subtitle}
            className="font-mono text-[10px] text-slate-400 dark:text-slate-500 truncate mt-0.5 pl-0.5"
          >
            {subtitle}
          </p>
        </div>

        <div className="flex items-center gap-1 shrink-0">
          {hasPreset && (
            <Sparkles className="h-3 w-3 text-amber-500" aria-label="包含高频预设" />
          )}
          {isHighRisk && (
            <span
              className="h-1.5 w-1.5 rounded-full bg-rose-500"
              title="高危接口，批量执行需确认且强制串行"
            />
          )}
        </div>
      </button>
    )
  }

  const renderBranch = (node: BatchTreeNode, depth: number) => {
    const isOpen = searchQuery.trim() ? true : Boolean(openCategories[node.pathKey])
    const guideX = 11 + depth * 12

    return (
      <div key={node.pathKey}>
        <button
          type="button"
          onClick={() => setOpenCategories((prev) => ({ ...prev, [node.pathKey]: !prev[node.pathKey] }))}
          style={{ paddingLeft: `${8 + depth * 12}px` }}
          className="w-full flex items-center justify-between pr-2.5 py-1.5 text-left hover:bg-slate-100/80 dark:hover:bg-slate-800/60 transition-colors group cursor-pointer"
        >
          <div className="flex items-center gap-1.5 min-w-0">
            <span className="text-slate-400 dark:text-slate-500 group-hover:text-blue-600 dark:group-hover:text-blue-400 shrink-0">
              {isOpen ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            </span>
            {isOpen ? (
              <FolderOpen className="h-3.5 w-3.5 text-amber-500/90 dark:text-amber-400/90 shrink-0" />
            ) : (
              <Folder className="h-3.5 w-3.5 text-slate-400 dark:text-slate-500 group-hover:text-amber-500 shrink-0" />
            )}
            <span
              className={`truncate ${
                depth === 0
                  ? 'text-xs font-bold text-slate-800 dark:text-slate-100'
                  : 'text-[11px] font-semibold text-slate-700 dark:text-slate-300'
              }`}
            >
              {node.name}
            </span>
          </div>
          <span className="font-mono text-[10px] text-slate-400 dark:text-slate-500 shrink-0 tabular-nums">
            {node.totalCount}
          </span>
        </button>

        {isOpen && (
          <div
            style={{
              backgroundImage: `linear-gradient(to right, transparent ${guideX}px, rgba(148, 163, 184, 0.25) ${guideX}px, rgba(148, 163, 184, 0.25) ${
                guideX + 1
              }px, transparent ${guideX + 1}px)`,
            }}
          >
            {node.subNodes.map((sub) => renderBranch(sub, depth + 1))}
            {node.apis.map((api) => renderApiLeaf(api, depth + 1))}
          </div>
        )}
      </div>
    )
  }

  return (
    <ApiSidebarShell
      title="接口目录"
      totalCount={apis.length}
      searchValue={rawSearch}
      onSearchChange={setRawSearch}
      onSearchClear={() => {
        setRawSearch('')
        setSearchQuery('')
      }}
      searchPlaceholder="搜索接口名、路径或缩写..."
      filterValue={activeFilter}
      filterOptions={filterChips.map((c) => ({ value: c.id, label: c.label, count: c.count }))}
      onFilterChange={(v) => setActiveFilter(v as BatchSidebarFilter)}
      filterAriaLabel="按接口类型筛选"
      matchedCount={filteredApis.length}
      showMatchCount={Boolean(searchQuery.trim())}
      canLocate={Boolean(selectedApiId)}
      onLocate={handleLocateActive}
      isAllExpanded={isAllExpanded}
      onToggleExpandAll={handleToggleAll}
      onCollapse={onCollapse}
      footer={
        <div className="shrink-0 px-3 py-1.5 border-t border-slate-200/80 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/60 flex items-center justify-between text-[10px] text-slate-500 dark:text-slate-400 font-mono">
          <span>
            显示 {filteredApis.length} / {apis.length}
          </span>
          {counts.highRiskCount > 0 && (
            <span className="text-rose-500 dark:text-rose-400">{counts.highRiskCount} 高危</span>
          )}
        </div>
      }
    >
      {isLoading && apis.length === 0 ? (
        <div className="flex flex-col items-center justify-center py-12 text-slate-400 gap-2">
          <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
          <span className="text-xs">加载目录中...</span>
        </div>
      ) : treeNodes.length === 0 ? (
        <div className="px-4 py-10 text-center text-xs text-slate-400 dark:text-slate-500">
          未找到匹配的接口
        </div>
      ) : (
        treeNodes.map((node) => renderBranch(node, 0))
      )}
    </ApiSidebarShell>
  )
}
