import React, { useMemo, useRef, useState, useEffect } from 'react'
import { safeHttpUrl } from '@/lib/safe-url'
import { motion, AnimatePresence } from 'framer-motion'
import {
  ChevronDown,
  ExternalLink,
  PanelLeftOpen,
  Plus,
  Search,
  X,
} from 'lucide-react'
import {
  ApiMeta,
  ApiTab,
  getCleanApiName,
  smartMatchApi,
} from '@/stores/apiStore'
import { getApiHttpMethod, getMethodBadgeClasses } from '@/lib/workbench-protocol'

export interface WorkbenchTabBarProps {
  tabs: ApiTab[]
  apis: ApiMeta[]
  activeTabId: string | null
  isSidebarOpen: boolean
  onToggleSidebar: () => void
  onSelectTab: (tabId: string) => void
  onOpenApi: (api: ApiMeta) => void
  onOpenAdhocTab: () => void
  onCloseTab: (tabId: string) => void
  onCloseOtherTabs: (tabId: string) => void
  onCloseTabsToRight: (tabId: string) => void
  onCloseAllTabs: () => void
  onEnsureAllApisLoaded: () => void
}

function getTabDisplayName(tab: ApiTab): string {
  if (tab.isAdhoc) {
    const raw = (tab.adhocUrl || '').trim()
    if (!raw) return '临时请求'
    const m = raw.match(/^(?:https?:\/\/)?([^/?#]+)(\/[^?#]*)?/i)
    if (m && m[2] && m[2] !== '/') return m[2]
    return m?.[1] || raw
  }
  return getCleanApiName(tab.api.name, tab.api.command, tab.api.action)
}

export const WorkbenchTabBar: React.FC<WorkbenchTabBarProps> = ({
  tabs,
  apis,
  activeTabId,
  isSidebarOpen,
  onToggleSidebar,
  onSelectTab,
  onOpenApi,
  onOpenAdhocTab,
  onCloseTab,
  onCloseOtherTabs,
  onCloseTabsToRight,
  onCloseAllTabs,
  onEnsureAllApisLoaded,
}) => {
  const [showDropdown, setShowDropdown] = useState(false)
  const [searchQuery, setSearchQuery] = useState('')
  const [contextMenu, setContextMenu] = useState<{
    visible: boolean
    x: number
    y: number
    tab: ApiTab | null
  }>({ visible: false, x: 0, y: 0, tab: null })

  const dropdownRef = useRef<HTMLDivElement>(null)
  const searchInputRef = useRef<HTMLInputElement>(null)
  const activeTabRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (activeTabId && activeTabRef.current) {
      requestAnimationFrame(() => {
        activeTabRef.current?.scrollIntoView({
          behavior: 'smooth',
          block: 'nearest',
          inline: 'nearest',
        })
      })
    }
  }, [activeTabId, tabs.length])

  useEffect(() => {
    const onOutside = (e: MouseEvent) => {
      if (dropdownRef.current && !dropdownRef.current.contains(e.target as Node)) {
        setShowDropdown(false)
      }
      setContextMenu((prev) => (prev.visible ? { ...prev, visible: false } : prev))
    }
    document.addEventListener('mousedown', onOutside)
    return () => document.removeEventListener('mousedown', onOutside)
  }, [])

  const filteredOpenTabs = useMemo(() => {
    if (!searchQuery.trim()) return tabs
    return tabs.filter((t) => smartMatchApi(t.api, searchQuery))
  }, [tabs, searchQuery])

  const availableApis = useMemo(() => {
    const openIds = new Set(tabs.map((t) => t.apiId))
    const list = apis.filter((a) => !openIds.has(a.api_id))
    if (!searchQuery.trim()) return list
    return list.filter((a) => smartMatchApi(a, searchQuery))
  }, [apis, tabs, searchQuery])

  const handleContextMenu = (e: React.MouseEvent, tab: ApiTab) => {
    e.preventDefault()
    e.stopPropagation()
    const menuWidth = 210
    const menuHeight = 200
    const x = Math.min(e.clientX, window.innerWidth - menuWidth - 8)
    const y = Math.min(e.clientY, window.innerHeight - menuHeight - 8)
    setContextMenu({ visible: true, x, y, tab })
  }

  return (
    <>
      <div className="relative flex items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-slate-100/90 dark:bg-slate-950/80 px-2 pt-1.5 select-none shrink-0 gap-1">
        {/* 桌面端收起侧栏后：标准左端展开按钮（不遮挡下方任何表格列） */}
        {!isSidebarOpen && (
          <button
            type="button"
            onClick={onToggleSidebar}
            title="展开 API 导航栏 (⌘B)"
            className="hidden lg:flex items-center justify-center h-7 w-7 mb-1 rounded-md text-slate-500 dark:text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-200/80 dark:hover:bg-slate-800 transition-colors cursor-pointer shrink-0"
          >
            <PanelLeftOpen className="h-4 w-4" />
          </button>
        )}

        {/* Tabs List */}
        <div className="flex items-center gap-1 overflow-x-auto min-w-0 flex-1 [scrollbar-width:none] [-ms-overflow-style:none] [&::-webkit-scrollbar]:hidden scroll-smooth">
          {tabs.map((tab) => {
            const isActive = tab.id === activeTabId
            const tabMethod = tab.isAdhoc
              ? (tab.adhocMethod || 'GET').toUpperCase()
              : getApiHttpMethod(tab.api)
            const cleanTabName = getTabDisplayName(tab)
            return (
              <div
                key={tab.id}
                ref={isActive ? activeTabRef : null}
                onClick={() => onSelectTab(tab.id)}
                onContextMenu={(e) => handleContextMenu(e, tab)}
                title={
                  tab.isAdhoc
                    ? `临时请求: ${tab.adhocUrl || '(未填写 URL)'}`
                    : `${cleanTabName} (${tab.api.command})`
                }
                className={`group relative flex items-center gap-1.5 h-8 px-2 rounded-t-lg text-xs transition-all cursor-pointer border-t-2 flex-1 shrink ${
                  isActive
                    ? 'min-w-[136px] max-w-[200px] bg-white dark:bg-slate-900 border-t-blue-500 text-slate-900 dark:text-slate-100 font-semibold shadow-2xs z-10'
                    : 'min-w-[118px] max-w-[180px] bg-slate-200/40 dark:bg-slate-900/40 hover:bg-slate-200/80 dark:hover:bg-slate-800/80 border-t-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                }`}
              >
                <span
                  className={`font-mono text-[9px] font-semibold px-1 py-0.2 rounded shrink-0 transition-colors border ${getMethodBadgeClasses(
                    tabMethod,
                    isActive ? 'active' : 'compact'
                  )}`}
                >
                  {tabMethod}
                </span>

                <span className="truncate flex-1 text-[11px] min-w-0" title={cleanTabName}>
                  {cleanTabName}
                </span>

                {tab.isModified && (
                  <span
                    title="草稿参数已变更"
                    className="h-1.5 w-1.5 rounded-full bg-amber-500 shrink-0"
                  />
                )}

                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation()
                    onCloseTab(tab.id)
                  }}
                  title="关闭标签页"
                  className={`rounded-full p-0.5 text-slate-400 dark:text-slate-500 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-200/80 dark:hover:bg-slate-750 transition-all cursor-pointer shrink-0 ml-auto ${
                    isActive ? 'block opacity-70 hover:opacity-100' : 'hidden group-hover:block'
                  }`}
                >
                  <X className="h-3 w-3" />
                </button>
              </div>
            )
          })}

          <button
            type="button"
            onClick={() => {
              setShowDropdown(true)
              onEnsureAllApisLoaded()
              window.setTimeout(() => searchInputRef.current?.focus(), 50)
            }}
            title="新建标签页 / 快捷打开接口"
            className="flex items-center justify-center h-7 w-7 rounded-md text-slate-500 dark:text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-200/80 dark:hover:bg-slate-800 transition-colors cursor-pointer shrink-0 ml-0.5"
          >
            <Plus className="h-4 w-4" />
          </button>

          <button
            type="button"
            onClick={onOpenAdhocTab}
            title="打开临时自由 HTTP 请求（无需提前注册服务）"
            className="flex items-center gap-1 h-7 px-2 rounded-md text-[11px] font-semibold text-slate-500 dark:text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-200/80 dark:hover:bg-slate-800 transition-colors cursor-pointer shrink-0 whitespace-nowrap"
          >
            <Plus className="h-3 w-3" />
            <span>临时请求</span>
          </button>
        </div>

        {/* Tab 搜索下拉 */}
        <div className="relative flex items-center shrink-0 pl-1 pb-1">
          <button
            type="button"
            onClick={() => {
              const next = !showDropdown
              setShowDropdown(next)
              if (next) {
                onEnsureAllApisLoaded()
                window.setTimeout(() => searchInputRef.current?.focus(), 50)
              }
            }}
            title="已打开标签列表与全局搜索"
            className={`flex items-center gap-1.5 h-7 px-2 rounded-lg border transition-all cursor-pointer text-xs font-semibold ${
              showDropdown
                ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 border-blue-300 dark:border-blue-500 shadow-2xs'
                : 'bg-white/80 dark:bg-slate-850 border-slate-200 dark:border-slate-750 text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white hover:bg-white dark:hover:bg-slate-800 hover:border-slate-300 dark:hover:border-slate-600'
            }`}
          >
            <span className="font-mono text-[11px] font-bold text-slate-500 dark:text-slate-400">
              {tabs.length}
            </span>
            <ChevronDown
              className={`h-3.5 w-3.5 transition-transform duration-150 ${
                showDropdown
                  ? 'rotate-180 text-blue-600 dark:text-blue-400'
                  : 'text-slate-400 dark:text-slate-500'
              }`}
            />
          </button>

          <AnimatePresence>
            {showDropdown && (
              <motion.div
                ref={dropdownRef}
                initial={{ opacity: 0, y: -4, scale: 0.98 }}
                animate={{ opacity: 1, y: 0, scale: 1 }}
                exit={{ opacity: 0, y: -4, scale: 0.98 }}
                transition={{ duration: 0.12 }}
                className="absolute top-9 right-0 z-50 w-80 max-w-[calc(100vw-24px)] max-h-[460px] flex flex-col rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-xl shadow-slate-900/10 dark:shadow-slate-950/60 overflow-hidden"
              >
                <div className="p-2 border-b border-slate-100 dark:border-slate-800 bg-slate-50/80 dark:bg-slate-950/60 flex items-center gap-1.5">
                  <Search className="h-3.5 w-3.5 text-slate-400 shrink-0 ml-1" />
                  <input
                    ref={searchInputRef}
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    placeholder={`搜索标签页或全量 ${apis.length || '所有'} 个接口...`}
                    className="w-full bg-transparent text-xs text-slate-800 dark:text-slate-200 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none"
                  />
                  {searchQuery && (
                    <button
                      type="button"
                      onClick={() => setSearchQuery('')}
                      className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 p-0.5 cursor-pointer"
                    >
                      <X className="h-3 w-3" />
                    </button>
                  )}
                </div>

                <div className="flex-1 overflow-y-auto p-1.5 space-y-2.5 [scrollbar-width:none]">
                  <div>
                    <div className="flex items-center justify-between px-2 py-1 text-[10px] font-bold text-slate-400 dark:text-slate-500 uppercase tracking-wider">
                      <span>已打开标签页</span>
                      <span className="font-mono">{filteredOpenTabs.length}</span>
                    </div>
                    {filteredOpenTabs.length === 0 ? (
                      <div className="text-center py-2 text-[11px] text-slate-400 dark:text-slate-500">
                        无匹配的已打开标签
                      </div>
                    ) : (
                      <div className="space-y-0.5">
                        {filteredOpenTabs.map((t) => {
                          const isActive = t.id === activeTabId
                          const m = t.isAdhoc
                            ? (t.adhocMethod || 'GET').toUpperCase()
                            : getApiHttpMethod(t.api)
                          return (
                            <div
                              key={t.id}
                              onClick={() => {
                                onSelectTab(t.id)
                                setShowDropdown(false)
                              }}
                              className={`group flex items-center justify-between px-2.5 py-1.5 rounded-lg text-xs cursor-pointer transition-colors ${
                                isActive
                                  ? 'bg-blue-50/80 dark:bg-blue-950/40 text-blue-900 dark:text-blue-200 font-semibold border-l-2 border-l-blue-500'
                                  : 'text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800'
                              }`}
                            >
                              <div className="flex items-center gap-1.5 min-w-0 flex-1">
                                <span
                                  className={`font-mono text-[9px] font-semibold border px-1 py-0.2 rounded shrink-0 ${getMethodBadgeClasses(
                                    m,
                                    'compact'
                                  )}`}
                                >
                                  {m}
                                </span>
                                <span className="truncate text-xs">{getTabDisplayName(t)}</span>
                                {t.isModified && (
                                  <span
                                    className="h-1.5 w-1.5 rounded-full bg-amber-500 shrink-0"
                                    title="已修改"
                                  />
                                )}
                              </div>
                              <div className="flex items-center gap-1 shrink-0 ml-1">
                                {isActive && (
                                  <span className="text-[10px] text-blue-600 dark:text-blue-400 bg-blue-100/60 dark:bg-blue-950/50 px-1.5 py-0.2 rounded font-mono">
                                    当前
                                  </span>
                                )}
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation()
                                    onCloseTab(t.id)
                                  }}
                                  title="关闭标签页"
                                  className="p-1 text-slate-400 hover:text-rose-600 rounded-md hover:bg-slate-200/60 dark:hover:bg-slate-700 opacity-60 group-hover:opacity-100 transition-opacity cursor-pointer"
                                >
                                  <X className="h-3 w-3" />
                                </button>
                              </div>
                            </div>
                          )
                        })}
                      </div>
                    )}
                  </div>

                  {availableApis.length > 0 && (
                    <div className="border-t border-slate-100 dark:border-slate-800 pt-1.5">
                      <div className="flex items-center justify-between px-2 py-1 text-[10px] font-bold text-slate-400 dark:text-slate-500 uppercase tracking-wider">
                        <span>{searchQuery ? '搜索结果接口' : '快捷打开其它接口'}</span>
                        <span className="font-mono">{availableApis.length}</span>
                      </div>
                      <div className="space-y-0.5 max-h-48 overflow-y-auto [scrollbar-width:none]">
                        {availableApis.slice(0, 30).map((api) => (
                          <div
                            key={api.api_id}
                            onClick={() => {
                              onOpenApi(api)
                              setShowDropdown(false)
                            }}
                            className="flex items-center justify-between px-2.5 py-1.5 rounded-lg text-xs cursor-pointer text-slate-700 dark:text-slate-300 hover:bg-blue-50/80 dark:hover:bg-blue-950/40 hover:text-blue-900 dark:hover:text-blue-200 transition-colors group"
                          >
                            <div className="min-w-0 flex-1">
                              <div className="flex items-center gap-1.5">
                                <span className="font-mono text-[9px] font-semibold text-slate-400 dark:text-slate-500 group-hover:text-blue-600 dark:group-hover:text-blue-400">
                                  [{api.category}]
                                </span>
                                <span className="truncate text-xs font-medium">
                                  {getCleanApiName(api.name, api.command, api.action)}
                                </span>
                              </div>
                              <p className="font-mono text-[10px] text-slate-400 dark:text-slate-500 truncate pl-0.5">
                                {api.command}
                              </p>
                            </div>
                            <Plus className="h-3.5 w-3.5 text-slate-300 dark:text-slate-600 group-hover:text-blue-600 dark:group-hover:text-blue-400 shrink-0 ml-1.5" />
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              </motion.div>
            )}
          </AnimatePresence>
        </div>
      </div>

      {/* 标签页右键菜单 */}
      <AnimatePresence>
        {contextMenu.visible && contextMenu.tab && (
          <motion.div
            initial={{ opacity: 0, scale: 0.95 }}
            animate={{ opacity: 1, scale: 1 }}
            exit={{ opacity: 0, scale: 0.95 }}
            transition={{ duration: 0.08 }}
            style={{ top: contextMenu.y, left: contextMenu.x }}
            className="fixed z-50 w-52 rounded-xl border border-slate-200/90 dark:border-slate-800 bg-white/95 dark:bg-slate-900/95 p-1 text-xs shadow-2xl backdrop-blur-md select-none"
            onMouseDown={(e) => e.stopPropagation()}
          >
            <div className="px-2.5 py-1 text-[10px] font-bold text-slate-400 dark:text-slate-500 border-b border-slate-100 dark:border-slate-800 mb-0.5 truncate">
              {getTabDisplayName(contextMenu.tab)}
            </div>
            <button
              type="button"
              onClick={() => {
                onCloseTab(contextMenu.tab!.id)
                setContextMenu((prev) => ({ ...prev, visible: false }))
              }}
              className="flex w-full items-center justify-between px-2.5 py-1.5 rounded-lg text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
            >
              <span>关闭标签页</span>
              <span className="font-mono text-[10px] text-slate-400">⌘W</span>
            </button>
            <button
              type="button"
              onClick={() => {
                onCloseTabsToRight(contextMenu.tab!.id)
                setContextMenu((prev) => ({ ...prev, visible: false }))
              }}
              className="flex w-full items-center justify-between px-2.5 py-1.5 rounded-lg text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
            >
              <span>关闭右侧标签页</span>
            </button>
            <button
              type="button"
              onClick={() => {
                onCloseOtherTabs(contextMenu.tab!.id)
                setContextMenu((prev) => ({ ...prev, visible: false }))
              }}
              className="flex w-full items-center justify-between px-2.5 py-1.5 rounded-lg text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
            >
              <span>关闭其他标签页</span>
            </button>
            <button
              type="button"
              onClick={() => {
                onCloseAllTabs()
                setContextMenu((prev) => ({ ...prev, visible: false }))
              }}
              className="flex w-full items-center justify-between px-2.5 py-1.5 rounded-lg text-rose-600 dark:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-950/40 cursor-pointer"
            >
              <span>关闭全部标签页</span>
            </button>
            {safeHttpUrl(contextMenu.tab.api.doc_url) && (
              <button
                type="button"
                onClick={() => {
                  const safeDocUrl = safeHttpUrl(contextMenu.tab!.api.doc_url)
                  if (safeDocUrl) {
                    window.open(safeDocUrl, '_blank', 'noopener,noreferrer')
                  }
                  setContextMenu((prev) => ({ ...prev, visible: false }))
                }}
                className="flex w-full items-center gap-2 px-2.5 py-1.5 mt-0.5 border-t border-slate-100 dark:border-slate-800 rounded-lg text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
              >
                <ExternalLink className="h-3.5 w-3.5 text-slate-400" />
                <span>查看官方文档</span>
              </button>
            )}
          </motion.div>
        )}
      </AnimatePresence>
    </>
  )
}
