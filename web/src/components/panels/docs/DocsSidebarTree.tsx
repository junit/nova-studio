import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  ChevronDown,
  ChevronRight,
  ChevronsDownUp,
  ChevronsUpDown,
  Folder,
  FolderOpen,
  Loader2,
  LocateFixed,
  PanelLeftClose,
  Search,
  X,
} from 'lucide-react'
import { Input } from '@/components/ui/input'
import {
  ApiMeta,
  CloudService,
  getCleanApiName,
  normalizeApiTreeSegments,
  smartMatchApi,
} from '@/stores/apiStore'
import { getApiHttpMethod, getMethodBadgeClasses } from '@/lib/workbench-protocol'
import type { DocSourceKind } from '@/lib/protocol-ui-adapters'
import type { DocSummary } from './types'

interface DocTreeNode {
  name: string
  pathKey: string
  level: number
  subNodes: DocTreeNode[]
  apis: ApiMeta[]
  totalCount: number
}

export type DocSidebarFilter = 'all' | 'synced' | 'not_synced' | 'read' | 'write' | 'high_risk'

interface DocsSidebarTreeProps {
  service: CloudService | null
  apis: ApiMeta[]
  isLoading: boolean
  selectedApiId: string | null
  onSelectApi: (api: ApiMeta) => void
  onCollapse: () => void
  docSourceKind: DocSourceKind
  usesPathSubtitle: boolean
  summary: DocSummary | null
}

function buildDocTree(apis: ApiMeta[], service: CloudService | null): DocTreeNode[] {
  const roots: DocTreeNode[] = []

  const getOrCreateNode = (list: DocTreeNode[], name: string, parentPath: string[], level: number) => {
    const existing = list.find((n) => n.name === name)
    if (existing) return existing
    const path = [...parentPath, name]
    const node: DocTreeNode = {
      name,
      pathKey: path.join(':::'),
      level,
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
      const node = getOrCreateNode(roots, '常规', [], 0)
      node.apis.push(api)
      continue
    }
    let currentList = roots
    let currentPath: string[] = []
    let targetNode: DocTreeNode | null = null
    segments.forEach((seg, idx) => {
      const node = getOrCreateNode(currentList, seg, currentPath, idx)
      currentPath = [...currentPath, seg]
      currentList = node.subNodes
      targetNode = node
    })
    if (targetNode) {
      ;(targetNode as DocTreeNode).apis.push(api)
    }
  }

  const calcTotal = (node: DocTreeNode): number => {
    let sum = node.apis.length
    for (const sub of node.subNodes) {
      sum += calcTotal(sub)
    }
    node.totalCount = sum
    return sum
  }
  roots.forEach(calcTotal)
  return roots
}

function collectAllKeys(nodes: DocTreeNode[]): Record<string, boolean> {
  const out: Record<string, boolean> = {}
  const walk = (n: DocTreeNode) => {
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

export const DocsSidebarTree: React.FC<DocsSidebarTreeProps> = ({
  service,
  apis,
  isLoading,
  selectedApiId,
  onSelectApi,
  onCollapse,
  docSourceKind,
  usesPathSubtitle,
  summary,
}) => {
  const [rawSearch, setRawSearch] = useState('')
  const [searchQuery, setSearchQuery] = useState('')
  const [activeFilter, setActiveFilter] = useState<DocSidebarFilter>('all')
  const [openCategories, setOpenCategories] = useState<Record<string, boolean>>({})
  const activeItemRef = useRef<HTMLButtonElement | null>(null)

  const isScraperService = docSourceKind === 'tencent_scraper'

  // Reset filter, expansion state & search when switching service
  useEffect(() => {
    setActiveFilter('all')
    setRawSearch('')
    setSearchQuery('')
    setOpenCategories({})
  }, [service?.id])

  // Debounce search input by 150ms for smooth large-catalog browsing
  useEffect(() => {
    const timer = setTimeout(() => setSearchQuery(rawSearch), 150)
    return () => clearTimeout(timer)
  }, [rawSearch])

  const syncedSet = useMemo(() => {
    if (!Array.isArray(summary?.synced_api_ids)) return null
    return new Set(summary!.synced_api_ids!)
  }, [summary?.synced_api_ids])

  const isApiSynced = (api: ApiMeta): boolean | null => {
    if (!isScraperService) return null
    if (syncedSet) return syncedSet.has(api.api_id)
    if (summary) return summary.not_synced_count === 0 && summary.total_apis > 0
    return null
  }

  const filterCounts = useMemo(() => {
    if (isScraperService) {
      let synced = 0
      let notSynced = 0
      if (syncedSet) {
        apis.forEach((a) => {
          if (syncedSet.has(a.api_id)) synced += 1
          else notSynced += 1
        })
      } else if (summary) {
        synced = summary.synced_count
        notSynced = summary.not_synced_count
      }
      return { total: apis.length, synced, notSynced, read: 0, write: 0, highRisk: 0 }
    }
    let read = 0
    let write = 0
    let highRisk = 0
    apis.forEach((a) => {
      const lvl = (a.access_level || '').toLowerCase()
      if (lvl === 'high_risk' || a.is_high_risk) highRisk += 1
      else if (lvl === 'read') read += 1
      else write += 1
    })
    return { total: apis.length, synced: 0, notSynced: 0, read, write, highRisk }
  }, [apis, isScraperService, syncedSet, summary])

  const filteredApis = useMemo(() => {
    return apis.filter((api) => {
      if (activeFilter !== 'all') {
        if (isScraperService) {
          const synced = isApiSynced(api)
          if (activeFilter === 'synced' && synced !== true) return false
          if (activeFilter === 'not_synced' && synced !== false) return false
        } else {
          const lvl = (api.access_level || '').toLowerCase()
          const isHigh = lvl === 'high_risk' || Boolean(api.is_high_risk)
          const isRead = !isHigh && lvl === 'read'
          if (activeFilter === 'high_risk' && !isHigh) return false
          if (activeFilter === 'read' && !isRead) return false
          if (activeFilter === 'write' && (isHigh || isRead)) return false
        }
      }
      if (searchQuery.trim() && !smartMatchApi(api, searchQuery)) {
        return false
      }
      return true
    })
  }, [apis, activeFilter, isScraperService, searchQuery, syncedSet, summary])

  const treeNodes = useMemo(() => buildDocTree(filteredApis, service), [filteredApis, service])

  // Auto-expand ancestors of the selected API (or the first root group if none expanded yet)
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

  const handleToggleCategory = (key: string) => {
    setOpenCategories((prev) => ({ ...prev, [key]: !prev[key] }))
  }

  const handleExpandAll = () => setOpenCategories(collectAllKeys(treeNodes))
  const handleCollapseAll = () => setOpenCategories({})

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

  const filterChips: Array<{ id: DocSidebarFilter; label: string; count: number }> = isScraperService
    ? [
        { id: 'all', label: '全部', count: filterCounts.total },
        { id: 'synced', label: '已同步', count: filterCounts.synced },
        { id: 'not_synced', label: '未同步', count: filterCounts.notSynced },
      ]
    : [
        { id: 'all', label: '全部', count: filterCounts.total },
        { id: 'read', label: '只读', count: filterCounts.read },
        { id: 'write', label: '写操作', count: filterCounts.write },
        { id: 'high_risk', label: '高危', count: filterCounts.highRisk },
      ]

  const renderApiLeaf = (api: ApiMeta, depth: number) => {
    const isActive = api.api_id === selectedApiId
    const displayName = getCleanApiName(api.name, api.command, api.action)
    const httpMethod = getApiHttpMethod(api)
    const methodBadgeClass = isActive
      ? 'bg-blue-600 text-white border-blue-600 font-bold'
      : getMethodBadgeClasses(httpMethod, 'compact')
    const subtitle = usesPathSubtitle && api.path_template ? api.path_template : api.command
    const synced = isApiSynced(api)
    const isHighRisk = (api.access_level || '').toLowerCase() === 'high_risk' || Boolean(api.is_high_risk)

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

        {/* 右侧状态指示点 */}
        {isScraperService ? (
          synced !== null && (
            <span
              className={`h-1.5 w-1.5 rounded-full shrink-0 ${
                synced ? 'bg-emerald-500' : 'bg-amber-400'
              }`}
              title={synced ? '官方文档已同步' : '尚未同步官方文档'}
            />
          )
        ) : (
          isHighRisk && (
            <span
              className="h-1.5 w-1.5 rounded-full bg-rose-500 shrink-0"
              title="高危接口，调用需审批"
            />
          )
        )}
      </button>
    )
  }

  const renderBranch = (node: DocTreeNode, depth: number) => {
    const isOpen = searchQuery.trim() ? true : Boolean(openCategories[node.pathKey])
    const guideX = 11 + depth * 12

    return (
      <div key={node.pathKey}>
        <button
          type="button"
          onClick={() => handleToggleCategory(node.pathKey)}
          style={{ paddingLeft: `${8 + depth * 12}px` }}
          className="w-full flex items-center justify-between pr-2.5 py-1.5 text-left hover:bg-slate-100/80 dark:hover:bg-slate-800/60 transition-colors group cursor-pointer"
        >
          <div className="flex items-center gap-1.5 min-w-0">
            <span className="text-slate-400 dark:text-slate-500 group-hover:text-blue-600 dark:group-hover:text-blue-400 shrink-0">
              {isOpen ? (
                <ChevronDown className="h-3.5 w-3.5" />
              ) : (
                <ChevronRight className="h-3.5 w-3.5" />
              )}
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
    <aside className="flex flex-col h-full w-full bg-white dark:bg-slate-900 select-none">
      {/* 搜索 + 动作工具条 */}
      <div className="shrink-0 p-2.5 border-b border-slate-200/80 dark:border-slate-800 space-y-2">
        <div className="flex items-center gap-1.5">
          <div className="relative flex-1 min-w-0">
            <Search className="absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-400 pointer-events-none" />
            <Input
              value={rawSearch}
              onChange={(e) => setRawSearch(e.target.value)}
              placeholder="搜索接口、路径或 Doc ID..."
              className="pl-8 pr-7 h-7 text-xs bg-slate-50 dark:bg-slate-850 border-slate-200 dark:border-slate-750 text-slate-900 dark:text-slate-100 focus-visible:ring-blue-500"
            />
            {rawSearch && (
              <button
                type="button"
                onClick={() => {
                  setRawSearch('')
                  setSearchQuery('')
                }}
                className="absolute right-2 top-1.5 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer"
                title="清空搜索"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            )}
          </div>

          <button
            type="button"
            onClick={handleLocateActive}
            disabled={!selectedApiId}
            className="p-1 rounded-md text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-30 cursor-pointer shrink-0"
            title="定位当前选中接口"
          >
            <LocateFixed className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={handleExpandAll}
            className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer shrink-0"
            title="展开全部目录"
          >
            <ChevronsUpDown className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={handleCollapseAll}
            className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer shrink-0"
            title="折叠全部目录"
          >
            <ChevronsDownUp className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={onCollapse}
            className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer shrink-0"
            title="收起目录栏"
          >
            <PanelLeftClose className="h-3.5 w-3.5" />
          </button>
        </div>

        {/* 快捷筛选胶囊 */}
        <div className="flex items-center gap-1 overflow-x-auto scrollbar-none">
          {filterChips.map((chip) => {
            const active = activeFilter === chip.id
            return (
              <button
                key={chip.id}
                type="button"
                onClick={() => setActiveFilter(chip.id)}
                className={`px-2 py-0.5 rounded-md text-[10px] font-medium transition-colors whitespace-nowrap cursor-pointer shrink-0 border ${
                  active
                    ? 'bg-blue-600 text-white border-blue-600 font-semibold'
                    : 'bg-slate-50 dark:bg-slate-850 text-slate-600 dark:text-slate-400 border-slate-200/80 dark:border-slate-750 hover:bg-slate-100 dark:hover:bg-slate-800'
                }`}
              >
                {chip.label}
                <span className={`ml-1 font-mono tabular-nums ${active ? 'text-blue-100' : 'text-slate-400'}`}>
                  {chip.count}
                </span>
              </button>
            )
          })}
        </div>
      </div>

      {/* 目录树主体 */}
      <div className="flex-1 overflow-y-auto py-1">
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
      </div>

      {/* 底部紧凑统计条 */}
      <div className="shrink-0 px-3 py-1.5 border-t border-slate-200/80 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/60 flex items-center justify-between text-[10px] text-slate-500 dark:text-slate-400 font-mono">
        <span>
          显示 {filteredApis.length} / {apis.length}
        </span>
        {isScraperService ? (
          summary ? (
            <span className="text-emerald-600 dark:text-emerald-400 font-semibold">
              已同步 {summary.synced_percent}%
            </span>
          ) : (
            <span>检测中...</span>
          )
        ) : (
          <span>
            {filterCounts.read} 读 · {filterCounts.write} 写
            {filterCounts.highRisk > 0 ? ` · ${filterCounts.highRisk} 高危` : ''}
          </span>
        )}
      </div>
    </aside>
  )
}
