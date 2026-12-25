import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  ChevronDown,
  ChevronRight,
  ChevronsDownUp,
  ChevronsUpDown,
  Folder,
  FolderOpen,
  Search,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SegmentedControl } from '@/components/ui/segmented-control'
import { inferApiAccessLevel } from '@/lib/mcp-policy'
import {
  ApiMeta,
  CloudService,
  getCleanApiName,
  normalizeApiTreeSegments,
} from '@/stores/apiStore'

export type McpApiRuleState = 'default' | 'allow' | 'deny'

interface McpTreeNode {
  name: string
  pathKey: string
  level: number
  isServiceRoot?: boolean
  subNodes: McpTreeNode[]
  apis: ApiMeta[]
  totalCount: number
  allowCount: number
  denyCount: number
  highRiskCount: number
}

const RISK_BADGE: Record<'read' | 'write' | 'high_risk', { label: string; className: string }> = {
  read: {
    label: '只读',
    className:
      'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/60 dark:text-emerald-300 dark:border-emerald-800',
  },
  write: {
    label: '写操作',
    className:
      'bg-blue-50 text-blue-700 border-blue-200 dark:bg-blue-950/60 dark:text-blue-300 dark:border-blue-800',
  },
  high_risk: {
    label: '高危',
    className:
      'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/60 dark:text-rose-300 dark:border-rose-800',
  },
}

function getEffectiveRuleState(
  apiId: string,
  allowSet: Set<string>,
  denySet: Set<string>
): McpApiRuleState {
  if (denySet.has(apiId)) return 'deny'
  if (allowSet.has(apiId)) return 'allow'
  return 'default'
}

function collectNodeApiIds(node: McpTreeNode): string[] {
  const ids: string[] = node.apis.map((api) => api.api_id)
  for (const sub of node.subNodes) {
    ids.push(...collectNodeApiIds(sub))
  }
  return ids
}

function collectAllTreeKeys(nodes: McpTreeNode[]): string[] {
  const keys: string[] = []
  const walk = (node: McpTreeNode) => {
    keys.push(node.pathKey)
    for (const sub of node.subNodes) {
      walk(sub)
    }
  }
  for (const node of nodes) {
    walk(node)
  }
  return keys
}

function buildMcpApiTree(
  apis: ApiMeta[],
  services: CloudService[],
  serviceFilter: string,
  allowSet: Set<string>,
  denySet: Set<string>,
  previewSamples: Record<string, { access_level?: 'read' | 'write' | 'high_risk' }>
): McpTreeNode[] {
  const serviceById = new Map<string, CloudService>()
  const serviceOrderMap = new Map<string, number>()
  services.forEach((s, idx) => {
    const key = s.id.toLowerCase()
    serviceById.set(key, s)
    serviceOrderMap.set(key, idx)
  })

  const roots: McpTreeNode[] = []
  const rootServiceKeys = new Map<string, string>()

  const getOrCreateChild = (
    list: McpTreeNode[],
    name: string,
    pathKey: string,
    level: number,
    isServiceRoot?: boolean
  ): McpTreeNode => {
    const existing = list.find((n) => n.pathKey === pathKey)
    if (existing) return existing
    const node: McpTreeNode = {
      name,
      pathKey,
      level,
      isServiceRoot,
      subNodes: [],
      apis: [],
      totalCount: 0,
      allowCount: 0,
      denyCount: 0,
      highRiskCount: 0,
    }
    list.push(node)
    return node
  }

  for (const api of apis) {
    const serviceKey = (api.service_type || 'im').toLowerCase()
    const service = serviceById.get(serviceKey) || null
    const segments = normalizeApiTreeSegments(api, service)

    let currentList = roots
    let currentKey = ''
    let targetNode: McpTreeNode | null = null
    let depth = 1

    if (serviceFilter === 'all') {
      const rootKey = `service::${serviceKey}`
      const rootLabel = service?.name || service?.shortName || serviceKey.toUpperCase()
      const rootNode = getOrCreateChild(currentList, rootLabel, rootKey, 1, true)
      rootServiceKeys.set(rootKey, serviceKey)
      currentList = rootNode.subNodes
      currentKey = rootKey
      targetNode = rootNode
      depth = 2
    }

    for (const seg of segments) {
      const nextKey = currentKey ? `${currentKey}:::${seg}` : seg
      const node = getOrCreateChild(currentList, seg, nextKey, depth)
      currentKey = nextKey
      currentList = node.subNodes
      targetNode = node
      depth += 1
    }

    if (targetNode) {
      targetNode.apis.push(api)
    }
  }

  if (serviceFilter === 'all') {
    roots.sort((a, b) => {
      const keyA = rootServiceKeys.get(a.pathKey) || ''
      const keyB = rootServiceKeys.get(b.pathKey) || ''
      const ordA = serviceOrderMap.get(keyA) ?? 999
      const ordB = serviceOrderMap.get(keyB) ?? 999
      if (ordA !== ordB) return ordA - ordB
      return a.name.localeCompare(b.name)
    })
  }

  const rollup = (node: McpTreeNode): void => {
    let total = node.apis.length
    let allow = 0
    let deny = 0
    let highRisk = 0

    for (const api of node.apis) {
      const rule = getEffectiveRuleState(api.api_id, allowSet, denySet)
      if (rule === 'allow') allow += 1
      else if (rule === 'deny') deny += 1
      const lvl = inferApiAccessLevel(api, previewSamples[api.api_id]?.access_level)
      if (lvl === 'high_risk') highRisk += 1
    }

    for (const sub of node.subNodes) {
      rollup(sub)
      total += sub.totalCount
      allow += sub.allowCount
      deny += sub.denyCount
      highRisk += sub.highRiskCount
    }

    node.totalCount = total
    node.allowCount = allow
    node.denyCount = deny
    node.highRiskCount = highRisk
  }

  for (const root of roots) {
    rollup(root)
  }

  return roots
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
      className="h-3.5 w-3.5 rounded border-slate-300 text-blue-600 focus:ring-blue-500 cursor-pointer shrink-0"
    />
  )
}

interface McpTreeBranchProps {
  node: McpTreeNode
  openKeys: Record<string, boolean>
  forceOpen: boolean
  selectedIds: Set<string>
  allowSet: Set<string>
  denySet: Set<string>
  previewSamples: Record<string, { access_level?: 'read' | 'write' | 'high_risk' }>
  onToggleNode: (key: string) => void
  onToggleSelectMany: (apiIds: string[], select: boolean) => void
  onToggleSelectOne: (apiId: string) => void
  onApplyApiRule: (apiIds: string[], state: McpApiRuleState) => void
}

const McpTreeBranch: React.FC<McpTreeBranchProps> = ({
  node,
  openKeys,
  forceOpen,
  selectedIds,
  allowSet,
  denySet,
  previewSamples,
  onToggleNode,
  onToggleSelectMany,
  onToggleSelectOne,
  onApplyApiRule,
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
    <div
      className={
        node.level === 1
          ? 'border-b border-slate-100 dark:border-slate-800 last:border-b-0'
          : ''
      }
    >
      <div
        role="button"
        tabIndex={0}
        aria-expanded={isOpen}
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
          <IndeterminateCheckbox
            checked={allSelected}
            indeterminate={someSelected}
            ariaLabel={`选择分组 ${node.name} 下的全部接口`}
            onChange={() => onToggleSelectMany(nodeApiIds, !allSelected)}
          />
          <span className="text-slate-400 dark:text-slate-500 shrink-0">
            {isOpen ? (
              <ChevronDown className="h-3.5 w-3.5" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5" />
            )}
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
          {node.allowCount > 0 && (
            <span className="rounded border border-emerald-200 dark:border-emerald-800 bg-emerald-50 dark:bg-emerald-950/60 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300">
              白 {node.allowCount}
            </span>
          )}
          {node.denyCount > 0 && (
            <span className="rounded border border-rose-200 dark:border-rose-800 bg-rose-50 dark:bg-rose-950/60 px-1.5 py-0.5 text-[10px] font-medium text-rose-700 dark:text-rose-300">
              禁 {node.denyCount}
            </span>
          )}
          <span className="font-mono text-[10px] text-slate-500 dark:text-slate-400 bg-white dark:bg-slate-800 px-1.5 py-0.5 rounded border border-slate-200 dark:border-slate-700">
            {node.totalCount}
          </span>
        </div>
      </div>

      {isOpen && (
        <div className="divide-y divide-slate-100/80 dark:divide-slate-800/70">
          {node.apis.map((api) => {
            const lvl = inferApiAccessLevel(api, previewSamples[api.api_id]?.access_level)
            const badge = RISK_BADGE[lvl] || RISK_BADGE.write
            const cleanName = getCleanApiName(api.name, api.command, api.action) || api.name
            const identifier = api.command || api.api_id
            const isSelected = selectedIds.has(api.api_id)
            const effectiveState = getEffectiveRuleState(api.api_id, allowSet, denySet)

            return (
              <div
                key={api.api_id}
                style={{ paddingLeft: `${26 + indentPx}px` }}
                className={`flex items-center justify-between gap-2 pr-3 py-1.5 text-xs transition-colors ${
                  isSelected
                    ? 'bg-blue-50/60 dark:bg-blue-950/25'
                    : 'bg-white dark:bg-slate-950/30 hover:bg-slate-50/80 dark:hover:bg-slate-800/40'
                }`}
              >
                <div className="flex items-center gap-2 min-w-0 flex-1">
                  <input
                    type="checkbox"
                    checked={isSelected}
                    aria-label={`选择接口 ${cleanName}`}
                    onChange={() => onToggleSelectOne(api.api_id)}
                    className="h-3.5 w-3.5 rounded border-slate-300 text-blue-600 focus:ring-blue-500 cursor-pointer shrink-0"
                  />
                  <span
                    className={`px-1.5 py-0.5 rounded border text-[10px] font-medium shrink-0 ${badge.className}`}
                  >
                    {badge.label}
                  </span>
                  <span
                    title={api.name}
                    className="font-medium text-slate-800 dark:text-slate-200 truncate"
                  >
                    {cleanName}
                  </span>
                  <span
                    title={identifier}
                    className="font-mono text-[11px] text-slate-400 dark:text-slate-500 truncate hidden md:inline"
                  >
                    {identifier}
                  </span>
                </div>

                <select
                  value={effectiveState}
                  aria-label={`设置接口 ${cleanName} 的 MCP 访问规则`}
                  onChange={(e) =>
                    onApplyApiRule([api.api_id], e.target.value as McpApiRuleState)
                  }
                  className={`h-7 rounded border px-1.5 text-[11px] shrink-0 bg-white dark:bg-slate-900 cursor-pointer ${
                    effectiveState === 'allow'
                      ? 'border-emerald-300 text-emerald-700 dark:border-emerald-800 dark:text-emerald-300'
                      : effectiveState === 'deny'
                        ? 'border-rose-300 text-rose-700 dark:border-rose-800 dark:text-rose-300'
                        : 'border-slate-200 text-slate-700 dark:border-slate-700 dark:text-slate-200'
                  }`}
                >
                  <option value="default">跟随策略</option>
                  <option value="allow">白名单</option>
                  <option value="deny">禁用</option>
                </select>
              </div>
            )
          })}

          {node.subNodes.map((child) => (
            <McpTreeBranch
              key={child.pathKey}
              node={child}
              openKeys={openKeys}
              forceOpen={forceOpen}
              selectedIds={selectedIds}
              allowSet={allowSet}
              denySet={denySet}
              previewSamples={previewSamples}
              onToggleNode={onToggleNode}
              onToggleSelectMany={onToggleSelectMany}
              onToggleSelectOne={onToggleSelectOne}
              onApplyApiRule={onApplyApiRule}
            />
          ))}
        </div>
      )}
    </div>
  )
}

export interface McpApiPolicyTreeProps {
  apis: ApiMeta[]
  services: CloudService[]
  allowApis: string[]
  denyApis: string[]
  previewSamples: Record<string, { access_level?: 'read' | 'write' | 'high_risk' }>
  onApplyApiRule: (apiIds: string[], state: McpApiRuleState) => void
  onClearAllAllow: () => void
  onClearAllDeny: () => void
  maxHeightClass?: string
}

export const McpApiPolicyTree: React.FC<McpApiPolicyTreeProps> = ({
  apis,
  services,
  allowApis,
  denyApis,
  previewSamples,
  onApplyApiRule,
  onClearAllAllow,
  onClearAllDeny,
  maxHeightClass = 'max-h-[460px]',
}) => {
  const [search, setSearch] = useState('')
  const [serviceFilter, setServiceFilter] = useState<string>('all')
  const [riskFilter, setRiskFilter] = useState<string>('all')
  const [ruleFilter, setRuleFilter] = useState<'all' | 'allowed' | 'denied'>('all')
  const [openKeys, setOpenKeys] = useState<Record<string, boolean>>({})
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set())
  const [batchTargetState, setBatchTargetState] = useState<McpApiRuleState>('allow')

  const allowSet = useMemo(() => new Set(allowApis), [allowApis])
  const denySet = useMemo(() => new Set(denyApis), [denyApis])

  const filteredApis = useMemo(() => {
    const q = search.trim().toLowerCase()
    return apis.filter((api) => {
      const st = (api.service_type || 'im').toLowerCase()
      if (serviceFilter !== 'all' && st !== serviceFilter.toLowerCase()) return false
      const inferredLevel = inferApiAccessLevel(api, previewSamples[api.api_id]?.access_level)
      if (riskFilter !== 'all' && inferredLevel !== riskFilter) return false
      const effectiveState = getEffectiveRuleState(api.api_id, allowSet, denySet)
      if (ruleFilter === 'allowed' && effectiveState !== 'allow') return false
      if (ruleFilter === 'denied' && effectiveState !== 'deny') return false
      if (!q) return true
      return (
        api.api_id.toLowerCase().includes(q) ||
        (api.command || '').toLowerCase().includes(q) ||
        (api.action || '').toLowerCase().includes(q) ||
        (api.name || '').toLowerCase().includes(q) ||
        (api.category || '').toLowerCase().includes(q) ||
        (api.subcategory || '').toLowerCase().includes(q) ||
        (api.path_template || '').toLowerCase().includes(q)
      )
    })
  }, [apis, search, serviceFilter, riskFilter, ruleFilter, allowSet, denySet, previewSamples])

  const treeNodes = useMemo(
    () =>
      buildMcpApiTree(
        filteredApis,
        services,
        serviceFilter,
        allowSet,
        denySet,
        previewSamples
      ),
    [filteredApis, services, serviceFilter, allowSet, denySet, previewSamples]
  )

  const allKeys = useMemo(() => collectAllTreeKeys(treeNodes), [treeNodes])
  const treeNodesRef = useRef<McpTreeNode[]>(treeNodes)
  treeNodesRef.current = treeNodes

  // Expand top-level groups when switching service filter or catalog size changes
  useEffect(() => {
    const currentRoots = treeNodesRef.current
    const initial: Record<string, boolean> = {}
    if (currentRoots.length <= 8) {
      for (const n of currentRoots) {
        initial[n.pathKey] = true
      }
    } else if (currentRoots.length > 0) {
      initial[currentRoots[0].pathKey] = true
    }
    setOpenKeys(initial)
  }, [serviceFilter, apis.length])

  // Drop selections that no longer exist in the loaded catalog
  useEffect(() => {
    const valid = new Set(apis.map((api) => api.api_id))
    setSelectedIds((prev) => {
      if (prev.size === 0) return prev
      const next = new Set<string>()
      prev.forEach((id) => {
        if (valid.has(id)) next.add(id)
      })
      return next.size === prev.size ? prev : next
    })
  }, [apis])

  const filteredIds = useMemo(() => filteredApis.map((api) => api.api_id), [filteredApis])
  const selectedFilteredCount = useMemo(
    () => filteredIds.reduce((cnt, id) => (selectedIds.has(id) ? cnt + 1 : cnt), 0),
    [filteredIds, selectedIds]
  )
  const allFilteredSelected =
    filteredIds.length > 0 && selectedFilteredCount === filteredIds.length
  const someFilteredSelected =
    selectedFilteredCount > 0 && selectedFilteredCount < filteredIds.length

  const hasActiveFilter =
    Boolean(search.trim()) || riskFilter !== 'all' || ruleFilter !== 'all'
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

  const handleApplyBatch = () => {
    if (selectedIds.size === 0) return
    onApplyApiRule(Array.from(selectedIds), batchTargetState)
    setSelectedIds(new Set())
  }

  return (
    <div className="space-y-2">
      {/* Filter & tree controls toolbar */}
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative flex-1 min-w-[200px]">
          <Search className="absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-400 pointer-events-none" />
          <Input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="搜索接口名称、分类、Action 或路径..."
            className="h-8 pl-8 pr-7 text-xs bg-white dark:bg-slate-900"
          />
          {search && (
            <button
              type="button"
              onClick={() => setSearch('')}
              aria-label="清空搜索"
              className="absolute right-2 top-2 text-slate-400 hover:text-slate-600 cursor-pointer"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          )}
        </div>

        <select
          value={serviceFilter}
          onChange={(e) => setServiceFilter(e.target.value)}
          aria-label="按服务筛选"
          className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs"
        >
          <option value="all">全部服务</option>
          {services.map((s) => (
            <option key={s.id} value={s.id}>
              {s.name}
            </option>
          ))}
        </select>

        <select
          value={riskFilter}
          onChange={(e) => setRiskFilter(e.target.value)}
          aria-label="按风控级别筛选"
          className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs"
        >
          <option value="all">全部风控</option>
          <option value="read">只读</option>
          <option value="write">写操作</option>
          <option value="high_risk">高危</option>
        </select>

        <SegmentedControl<'all' | 'allowed' | 'denied'>
          ariaLabel="按黑白名单状态筛选"
          size="sm"
          value={ruleFilter}
          onChange={setRuleFilter}
          options={[
            { value: 'all', label: '全部' },
            { value: 'allowed', label: `已加白 ${allowApis.length}` },
            { value: 'denied', label: `已禁用 ${denyApis.length}` },
          ]}
        />

        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={handleToggleAll}
          className="h-8 px-2.5 text-xs gap-1 shrink-0 cursor-pointer"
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

      {/* Batch action bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-900/60 px-3 py-1.5 text-xs">
        <div className="flex items-center gap-2.5 tabular-nums">
          <label className="inline-flex items-center gap-1.5 cursor-pointer text-slate-600 dark:text-slate-300">
            <IndeterminateCheckbox
              checked={allFilteredSelected}
              indeterminate={someFilteredSelected}
              ariaLabel="全选当前筛选出的接口"
              onChange={() => handleToggleSelectMany(filteredIds, !allFilteredSelected)}
            />
            <span>全选当前 ({filteredApis.length})</span>
          </label>
          <span className="text-slate-400">|</span>
          <span className="text-slate-500 dark:text-slate-400">
            共 {treeNodes.length} 个分组 · 已选{' '}
            <strong className="text-blue-700 dark:text-blue-300">{selectedIds.size}</strong> 项
          </span>
        </div>

        {selectedIds.size > 0 ? (
          <div className="flex items-center gap-1.5 flex-wrap">
            <select
              value={batchTargetState}
              onChange={(e) => setBatchTargetState(e.target.value as McpApiRuleState)}
              aria-label="批量目标规则"
              className="h-7 rounded border border-blue-300 dark:border-blue-800 bg-white dark:bg-slate-900 px-2 text-[11px]"
            >
              <option value="allow">批量设为：白名单</option>
              <option value="deny">批量设为：禁用</option>
              <option value="default">批量恢复：跟随策略</option>
            </select>
            <Button
              type="button"
              size="sm"
              onClick={handleApplyBatch}
              className="h-7 px-2.5 text-[11px] bg-blue-600 hover:bg-blue-700 text-white cursor-pointer"
            >
              应用到 {selectedIds.size} 项
            </Button>
            <button
              type="button"
              onClick={() => setSelectedIds(new Set())}
              className="text-[11px] text-slate-500 hover:text-slate-800 dark:hover:text-slate-200 px-1 cursor-pointer"
            >
              取消
            </button>
          </div>
        ) : (
          <div className="flex items-center gap-2.5 text-[11px]">
            {allowApis.length > 0 && (
              <button
                type="button"
                onClick={onClearAllAllow}
                className="text-emerald-700 dark:text-emerald-400 hover:underline cursor-pointer"
              >
                清空全部白名单 ({allowApis.length})
              </button>
            )}
            {denyApis.length > 0 && (
              <button
                type="button"
                onClick={onClearAllDeny}
                className="text-rose-600 dark:text-rose-400 hover:underline cursor-pointer"
              >
                清空全部黑名单 ({denyApis.length})
              </button>
            )}
          </div>
        )}
      </div>

      {/* Collapsible tree viewport */}
      <div
        className={`${maxHeightClass} overflow-y-auto rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-950/30`}
      >
        {treeNodes.length === 0 ? (
          <div className="py-8 px-4 text-center text-xs text-slate-400">
            {apis.length === 0 ? '暂无可用的接口目录。' : '没有符合当前筛选条件的接口。'}
          </div>
        ) : (
          treeNodes.map((node) => (
            <McpTreeBranch
              key={node.pathKey}
              node={node}
              openKeys={openKeys}
              forceOpen={hasActiveFilter}
              selectedIds={selectedIds}
              allowSet={allowSet}
              denySet={denySet}
              previewSamples={previewSamples}
              onToggleNode={handleToggleNode}
              onToggleSelectMany={handleToggleSelectMany}
              onToggleSelectOne={handleToggleSelectOne}
              onApplyApiRule={onApplyApiRule}
            />
          ))
        )}
      </div>
    </div>
  )
}
