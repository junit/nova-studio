import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  Search,
  X,
  ChevronRight,
  ChevronDown,
  ChevronsUpDown,
  ChevronsDownUp,
  Folder,
  FolderOpen,
  Code2,
  Layers,
  Check,
  LocateFixed,
  PanelLeftClose,
} from 'lucide-react'
import { Input } from '@/components/ui/input'
import {
  useApiStore,
  smartMatchApi,
  ApiMeta,
  DEFAULT_CLOUD_SERVICES,
  getCleanApiName,
  normalizeApiTreeSegments,
} from '@/stores/apiStore'
import { useBatchStore } from '@/stores/batchStore'
import { getApiHttpMethod, getMethodBadgeClasses, resolveProtocolCapabilities } from '@/lib/workbench-protocol'

export interface TreeNode {
  name: string
  path: string[]
  pathKey: string
  level: number
  subNodes: TreeNode[]
  apis: ApiMeta[]
  totalCount: number
}

interface ApiItemProps {
  api: ApiMeta
  isActive: boolean
  isBatchTarget: boolean
  usesPathSubtitle: boolean
  depth: number
  activeItemRef?: React.RefObject<HTMLDivElement | null>
  onSelect: (api: ApiMeta) => void
  onSetBatchTarget: (e: React.MouseEvent, api: ApiMeta) => void
}

const ApiItem: React.FC<ApiItemProps> = ({
  api,
  isActive,
  isBatchTarget,
  usesPathSubtitle,
  depth,
  activeItemRef,
  onSelect,
  onSetBatchTarget,
}) => {
  const displayName = getCleanApiName(api.name, api.command, api.action)
  const httpMethod = getApiHttpMethod(api)
  const methodBadgeClass = isActive
    ? 'bg-blue-600 text-white border-blue-600 font-bold'
    : getMethodBadgeClasses(httpMethod, 'compact')
  const subtitle = usesPathSubtitle && api.path_template ? api.path_template : api.command

  return (
    <div
      ref={isActive ? activeItemRef : undefined}
      onClick={() => onSelect(api)}
      style={{ paddingLeft: `${12 + depth * 12}px` }}
      className={`group relative flex items-center justify-between pr-2 py-1.5 cursor-pointer transition-colors border-l-2 ${
        isActive
          ? 'bg-blue-50/90 dark:bg-blue-950/45 text-slate-900 dark:text-blue-100 border-l-blue-500 font-semibold'
          : 'text-slate-700 dark:text-slate-300 hover:bg-slate-100/80 dark:hover:bg-slate-800/60 hover:text-slate-900 dark:hover:text-slate-100 border-l-transparent'
      }`}
    >
      <div className="min-w-0 flex-1 pr-1">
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

      <button
        type="button"
        onClick={(e) => onSetBatchTarget(e, api)}
        title={isBatchTarget ? '已设为批量调用目标' : '设为批量调用目标'}
        className={`rounded p-1 transition-all cursor-pointer shrink-0 ${
          isBatchTarget
            ? 'opacity-100 bg-emerald-100 dark:bg-emerald-950 text-emerald-700 dark:text-emerald-400'
            : 'opacity-0 group-hover:opacity-100 focus:opacity-100 hover:bg-slate-200 dark:hover:bg-slate-700 text-slate-400 hover:text-slate-800 dark:hover:text-slate-200'
        }`}
      >
        {isBatchTarget ? <Check className="h-3 w-3" /> : <Layers className="h-3 w-3" />}
      </button>
    </div>
  )
}

interface TreeBranchProps {
  node: TreeNode
  depth: number
  openCategories: Record<string, boolean>
  searchQuery: string
  activeApi: ApiMeta | null
  batchApiId: string | null
  usesPathSubtitle: boolean
  activeItemRef: React.RefObject<HTMLDivElement | null>
  toggleCategory: (key: string) => void
  onSelectApi: (api: ApiMeta) => void
  onSetBatchTarget: (e: React.MouseEvent, api: ApiMeta) => void
}

const TreeBranch: React.FC<TreeBranchProps> = ({
  node,
  depth,
  openCategories,
  searchQuery,
  activeApi,
  batchApiId,
  usesPathSubtitle,
  activeItemRef,
  toggleCategory,
  onSelectApi,
  onSetBatchTarget,
}) => {
  const isOpen = searchQuery.trim() ? true : Boolean(openCategories[node.pathKey])
  const guideX = 11 + depth * 12

  return (
    <div>
      <button
        type="button"
        onClick={() => toggleCategory(node.pathKey)}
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
            backgroundImage: `linear-gradient(to right, transparent ${guideX}px, rgba(148,163,184,0.22) ${guideX}px, rgba(148,163,184,0.22) ${guideX + 1}px, transparent ${guideX + 1}px)`,
          }}
        >
          {node.apis.map((api) => (
            <ApiItem
              key={api.api_id}
              api={api}
              isActive={activeApi?.api_id === api.api_id}
              isBatchTarget={batchApiId === api.api_id}
              usesPathSubtitle={usesPathSubtitle}
              depth={depth + 1}
              activeItemRef={activeItemRef}
              onSelect={onSelectApi}
              onSetBatchTarget={onSetBatchTarget}
            />
          ))}
          {node.subNodes.map((child) => (
            <TreeBranch
              key={child.pathKey}
              node={child}
              depth={depth + 1}
              openCategories={openCategories}
              searchQuery={searchQuery}
              activeApi={activeApi}
              batchApiId={batchApiId}
              usesPathSubtitle={usesPathSubtitle}
              activeItemRef={activeItemRef}
              toggleCategory={toggleCategory}
              onSelectApi={onSelectApi}
              onSetBatchTarget={onSetBatchTarget}
            />
          ))}
        </div>
      )}
    </div>
  )
}

interface ApiTreePanelProps {
  onNavigateToBatch?: () => void
  onCloseSidebar?: () => void
  isMobile?: boolean
}

export const ApiTreePanel: React.FC<ApiTreePanelProps> = ({
  onNavigateToBatch,
  onCloseSidebar,
  isMobile,
}) => {
  const {
    apis,
    activeApi,
    searchQuery,
    openCategories,
    activeServiceId,
    openTab,
    showToast,
    setSearchQuery,
    toggleCategory,
    expandAncestorsForApi,
    cloudServices,
    loadingServiceApis,
    attemptedServices,
  } = useApiStore()

  const { setApiId, apiId: batchApiId } = useBatchStore()
  const [localSearch, setLocalSearch] = useState(searchQuery)
  const activeItemRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    setLocalSearch(searchQuery)
  }, [searchQuery])

  useEffect(() => {
    const timer = window.setTimeout(() => {
      if (localSearch !== searchQuery) {
        setSearchQuery(localSearch)
      }
    }, 150)
    return () => window.clearTimeout(timer)
  }, [localSearch, searchQuery, setSearchQuery])

  const availableServices =
    cloudServices && cloudServices.length > 0 ? cloudServices : DEFAULT_CLOUD_SERVICES

  const currentService = useMemo(() => {
    return availableServices.find((s) => s.id === activeServiceId) || availableServices[0]
  }, [availableServices, activeServiceId])

  const serviceCaps = useMemo(
    () => resolveProtocolCapabilities(null, currentService),
    [currentService]
  )
  const usesPathSubtitle = Boolean(serviceCaps.supports_path_params || serviceCaps.supports_query_params)

  const currentServiceApis = useMemo(() => {
    return apis.filter((api) => (api.service_type || 'im') === activeServiceId)
  }, [apis, activeServiceId])

  const filteredApis = useMemo(() => {
    if (!searchQuery.trim()) return currentServiceApis
    return currentServiceApis.filter((api) => smartMatchApi(api, searchQuery))
  }, [currentServiceApis, searchQuery])

  const treeRoots = useMemo<TreeNode[]>(() => {
    interface InternalNode {
      name: string
      path: string[]
      pathKey: string
      level: number
      children: Map<string, InternalNode>
      apis: ApiMeta[]
    }

    const rootMap = new Map<string, InternalNode>()

    filteredApis.forEach((api) => {
      const segments = normalizeApiTreeSegments(api, currentService)

      let currentMap = rootMap
      let currentPath: string[] = []

      segments.forEach((seg, idx) => {
        currentPath = [...currentPath, seg]
        const pathKey = currentPath.join(':::')
        const level = idx + 1

        if (!currentMap.has(seg)) {
          currentMap.set(seg, {
            name: seg,
            path: currentPath,
            pathKey,
            level,
            children: new Map(),
            apis: [],
          })
        }

        const node = currentMap.get(seg)!
        if (idx === segments.length - 1) {
          node.apis.push(api)
        }
        currentMap = node.children
      })
    })

    function convert(node: InternalNode): TreeNode {
      const subNodes = Array.from(node.children.values()).map(convert)
      const directCount = node.apis.length
      const childCount = subNodes.reduce((sum, n) => sum + n.totalCount, 0)
      return {
        name: node.name,
        path: node.path,
        pathKey: node.pathKey,
        level: node.level,
        subNodes,
        apis: node.apis,
        totalCount: directCount + childCount,
      }
    }

    return Array.from(rootMap.values()).map(convert)
  }, [filteredApis, currentService])

  // Auto-expand ancestor directories and gently scroll active item into view when activeApi changes
  useEffect(() => {
    if (
      activeApi &&
      activeApi.service_type !== '__adhoc__' &&
      (activeApi.service_type || 'im') === activeServiceId &&
      !searchQuery.trim()
    ) {
      expandAncestorsForApi(activeApi)
      const timer = window.setTimeout(() => {
        activeItemRef.current?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
      }, 60)
      return () => window.clearTimeout(timer)
    }
  }, [activeApi?.api_id, activeServiceId, searchQuery, expandAncestorsForApi])

  const handleLocateActive = () => {
    if (!activeApi || activeApi.service_type === '__adhoc__') return
    if (localSearch) {
      setLocalSearch('')
      setSearchQuery('')
    }
    expandAncestorsForApi(activeApi)
    window.setTimeout(() => {
      activeItemRef.current?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    }, 60)
  }

  const isAllExpanded = useMemo(() => {
    if (treeRoots.length === 0) return false
    const checkNode = (n: TreeNode): boolean => {
      if (!openCategories[n.pathKey]) return false
      return n.subNodes.every(checkNode)
    }
    return treeRoots.every(checkNode)
  }, [treeRoots, openCategories])

  const handleToggleAll = () => {
    const nextOpen = { ...openCategories }
    const walk = (nodes: TreeNode[], open: boolean) => {
      for (const n of nodes) {
        if (open) nextOpen[n.pathKey] = true
        else delete nextOpen[n.pathKey]
        if (n.subNodes.length > 0) walk(n.subNodes, open)
      }
    }
    walk(treeRoots, !isAllExpanded)
    useApiStore.setState({ openCategories: nextOpen })
  }

  const handleSelectApi = (api: ApiMeta) => {
    openTab(api)
    const isSmallScreen = isMobile ?? (typeof window !== 'undefined' ? window.innerWidth < 1024 : false)
    if (isSmallScreen) {
      onCloseSidebar?.()
    }
  }

  const handleSetBatchTarget = (e: React.MouseEvent, api: ApiMeta) => {
    e.stopPropagation()
    setApiId(api.api_id)
    showToast({
      type: 'success',
      message: `已将「${api.name}」设为批处理目标接口`,
      actionLabel: '前往批处理中心 →',
      onAction: onNavigateToBatch,
    })
  }

  const isActiveApiInCurrentTree =
    Boolean(activeApi) &&
    activeApi?.service_type !== '__adhoc__' &&
    (activeApi?.service_type || 'im') === activeServiceId

  return (
    <div className="flex h-full w-full flex-col bg-white dark:bg-slate-900 border-r border-slate-200 dark:border-slate-800 select-none overflow-hidden">
      {/* 服务上下文与收起按钮栏 */}
      <div className="flex items-center justify-between gap-2 px-3 py-2 border-b border-slate-100 dark:border-slate-800 bg-slate-50/80 dark:bg-slate-950/60 shrink-0">
        <div className="flex items-center gap-1.5 min-w-0">
          <span className="text-xs font-bold text-slate-800 dark:text-slate-100 truncate">
            {currentService?.shortName || currentService?.name || activeServiceId}
          </span>
          {currentService?.tag && (
            <span className="font-mono text-[9px] px-1.5 py-0.5 rounded bg-slate-200/70 dark:bg-slate-800 text-slate-500 dark:text-slate-400 shrink-0">
              {currentService.tag}
            </span>
          )}
          <span className="font-mono text-[10px] text-slate-400 dark:text-slate-500 shrink-0 tabular-nums">
            {currentServiceApis.length}
          </span>
        </div>

        <div className="flex items-center gap-0.5 shrink-0">
          {isActiveApiInCurrentTree && (
            <button
              type="button"
              onClick={handleLocateActive}
              title="定位到当前打开的接口"
              className="p-1 rounded-md text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-200/70 dark:hover:bg-slate-800 cursor-pointer transition-colors"
            >
              <LocateFixed className="h-3.5 w-3.5" />
            </button>
          )}
          <button
            type="button"
            onClick={handleToggleAll}
            title={isAllExpanded ? '全部折叠' : '全部展开'}
            className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-200/70 dark:hover:bg-slate-800 cursor-pointer transition-colors"
          >
            {isAllExpanded ? (
              <ChevronsDownUp className="h-3.5 w-3.5" />
            ) : (
              <ChevronsUpDown className="h-3.5 w-3.5" />
            )}
          </button>
          {onCloseSidebar && (
            <button
              type="button"
              onClick={onCloseSidebar}
              title="收起导航栏 (⌘B)"
              className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-200/70 dark:hover:bg-slate-800 cursor-pointer transition-colors"
            >
              <PanelLeftClose className="h-3.5 w-3.5 hidden lg:block" />
              <X className="h-4 w-4 lg:hidden" />
            </button>
          )}
        </div>
      </div>

      {/* 搜索输入框（带 150ms 防抖） */}
      <div className="p-2 border-b border-slate-100 dark:border-slate-800 shrink-0">
        <div className="relative flex items-center">
          <Search className="absolute left-2.5 h-3.5 w-3.5 text-slate-400 pointer-events-none" />
          <Input
            value={localSearch}
            onChange={(e) => setLocalSearch(e.target.value)}
            placeholder="搜索接口名、路径或缩写..."
            className="pl-8 pr-7 h-7.5 text-xs bg-slate-50/70 dark:bg-slate-950/60 border-slate-200 dark:border-slate-750 text-slate-900 dark:text-slate-100 focus-visible:ring-blue-500"
          />
          {localSearch && (
            <button
              type="button"
              onClick={() => {
                setLocalSearch('')
                setSearchQuery('')
              }}
              className="absolute right-2 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 p-0.5 cursor-pointer"
            >
              <X className="h-3 w-3" />
            </button>
          )}
        </div>
        {searchQuery.trim() && (
          <div className="pt-1.5 px-1 text-[10px] text-blue-600 dark:text-blue-400">
            匹配 {filteredApis.length} / {currentServiceApis.length} 项接口
          </div>
        )}
      </div>

      {/* 扁平高密度导引线树形列表 */}
      <div className="flex-1 overflow-y-auto py-1">
        {(loadingServiceApis[activeServiceId] || !attemptedServices[activeServiceId]) && currentServiceApis.length === 0 ? (
          <div className="flex flex-col items-center justify-center p-8 text-center text-slate-400 dark:text-slate-500">
            <Code2 className="h-7 w-7 mb-2 stroke-1 text-blue-400" />
            <p className="text-xs font-medium text-slate-600 dark:text-slate-400">
              正在加载 {currentService?.shortName || currentService?.name} 接口目录...
            </p>
          </div>
        ) : treeRoots.length === 0 ? (
          <div className="flex flex-col items-center justify-center p-8 text-center text-slate-400 dark:text-slate-500">
            <Code2 className="h-8 w-8 mb-2 stroke-1 text-slate-300 dark:text-slate-700" />
            <p className="text-xs font-semibold text-slate-600 dark:text-slate-400">
              未找到匹配的接口
            </p>
            <p className="text-[11px] mt-1 text-slate-400 dark:text-slate-500">
              支持按中文名、路径、命令名或首字母缩写检索
            </p>
          </div>
        ) : (
          treeRoots.map((catNode) => (
            <TreeBranch
              key={catNode.pathKey}
              node={catNode}
              depth={0}
              openCategories={openCategories}
              searchQuery={searchQuery}
              activeApi={activeApi}
              batchApiId={batchApiId}
              usesPathSubtitle={usesPathSubtitle}
              activeItemRef={activeItemRef}
              toggleCategory={toggleCategory}
              onSelectApi={handleSelectApi}
              onSetBatchTarget={handleSetBatchTarget}
            />
          ))
        )}
      </div>
    </div>
  )
}
