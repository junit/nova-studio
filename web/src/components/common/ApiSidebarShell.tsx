import React, { useEffect, useState } from 'react'
import {
  ChevronsDownUp,
  ChevronsUpDown,
  LocateFixed,
  PanelLeftClose,
  Search,
  X,
} from 'lucide-react'
import { Input } from '@/components/ui/input'

export interface SidebarFilterOption {
  value: string
  label: string
  count?: number
}

interface ApiSidebarShellProps {
  title?: string
  totalCount: number
  searchValue: string
  onSearchChange: (val: string) => void
  onSearchClear: () => void
  searchPlaceholder?: string
  filterValue?: string
  filterOptions?: SidebarFilterOption[]
  onFilterChange?: (val: string) => void
  filterAriaLabel?: string
  matchedCount?: number
  showMatchCount?: boolean
  canLocate?: boolean
  onLocate?: () => void
  isAllExpanded?: boolean
  onToggleExpandAll?: () => void
  onCollapse?: () => void
  footer?: React.ReactNode
  children: React.ReactNode
}

/**
 * Shared left sidebar chrome used by Workbench, DocsCenter, and BatchCenter:
 * - Row 1: clean title + count pill | locate, expand/collapse-all toggle, collapse sidebar
 * - Row 2: search bar + optional inline filter dropdown
 */
export const ApiSidebarShell: React.FC<ApiSidebarShellProps> = ({
  title = '接口目录',
  totalCount,
  searchValue,
  onSearchChange,
  onSearchClear,
  searchPlaceholder = '搜索接口名、路径或缩写...',
  filterValue,
  filterOptions,
  onFilterChange,
  filterAriaLabel = '筛选接口',
  matchedCount,
  showMatchCount,
  canLocate = false,
  onLocate,
  isAllExpanded = false,
  onToggleExpandAll,
  onCollapse,
  footer,
  children,
}) => {
  const showInlineFilter = Boolean(filterOptions && filterOptions.length > 1 && onFilterChange)

  return (
    <div className="flex h-full w-full flex-col bg-white dark:bg-slate-900 border-r border-slate-200 dark:border-slate-800 select-none overflow-hidden">
      {/* Row 1: 简洁统一的目录标题 + 数量徽标 + 动作图标栏 */}
      <div className="flex items-center justify-between gap-2 px-3 py-2 border-b border-slate-100 dark:border-slate-800 bg-slate-50/80 dark:bg-slate-950/60 shrink-0">
        <div className="flex items-center gap-1.5 min-w-0">
          <span className="text-xs font-bold text-slate-800 dark:text-slate-100 truncate">
            {title}
          </span>
          <span className="rounded-full bg-slate-200/70 dark:bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] leading-none text-slate-500 dark:text-slate-400 shrink-0 tabular-nums">
            {totalCount}
          </span>
        </div>

        <div className="flex items-center gap-0.5 shrink-0">
          {onLocate && (
            <button
              type="button"
              onClick={onLocate}
              disabled={!canLocate}
              title="定位到当前选中的接口"
              className="p-1 rounded-md text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-200/70 dark:hover:bg-slate-800 disabled:opacity-30 cursor-pointer transition-colors"
            >
              <LocateFixed className="h-3.5 w-3.5" />
            </button>
          )}
          {onToggleExpandAll && (
            <button
              type="button"
              onClick={onToggleExpandAll}
              title={isAllExpanded ? '全部折叠' : '全部展开'}
              className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-200/70 dark:hover:bg-slate-800 cursor-pointer transition-colors"
            >
              {isAllExpanded ? (
                <ChevronsDownUp className="h-3.5 w-3.5" />
              ) : (
                <ChevronsUpDown className="h-3.5 w-3.5" />
              )}
            </button>
          )}
          {onCollapse && (
            <button
              type="button"
              onClick={onCollapse}
              title="收起导航栏 (⌘B)"
              className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-200/70 dark:hover:bg-slate-800 cursor-pointer transition-colors"
            >
              <PanelLeftClose className="h-3.5 w-3.5 hidden lg:block" />
              <X className="h-4 w-4 lg:hidden" />
            </button>
          )}
        </div>
      </div>

      {/* Row 2: 搜索输入框 + 可选内联筛选下拉 */}
      <div className="p-2 border-b border-slate-100 dark:border-slate-800 shrink-0 space-y-1.5">
        <div className="flex items-center gap-1.5">
          <div className="relative flex flex-1 min-w-0 items-center">
            <Search className="absolute left-2.5 h-3.5 w-3.5 text-slate-400 pointer-events-none" />
            <Input
              value={searchValue}
              onChange={(e) => onSearchChange(e.target.value)}
              placeholder={searchPlaceholder}
              className="pl-8 pr-7 h-7.5 text-xs bg-slate-50/70 dark:bg-slate-950/60 border-slate-200 dark:border-slate-750 text-slate-900 dark:text-slate-100 focus-visible:ring-blue-500"
            />
            {searchValue && (
              <button
                type="button"
                onClick={onSearchClear}
                title="清空搜索"
                className="absolute right-2 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 p-0.5 cursor-pointer"
              >
                <X className="h-3 w-3" />
              </button>
            )}
          </div>
          {showInlineFilter && (
            <select
              aria-label={filterAriaLabel}
              value={filterValue}
              onChange={(e) => onFilterChange?.(e.target.value)}
              className="h-7.5 max-w-[108px] shrink-0 rounded-md border border-slate-200 dark:border-slate-750 bg-slate-50/70 dark:bg-slate-950/60 px-1.5 text-[11px] font-medium text-slate-700 dark:text-slate-200 focus:outline-none focus:ring-1 focus:ring-blue-500 cursor-pointer"
            >
              {filterOptions!.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                  {opt.count !== undefined ? ` (${opt.count})` : ''}
                </option>
              ))}
            </select>
          )}
        </div>
        {showMatchCount && matchedCount !== undefined && (
          <div className="px-1 text-[10px] text-blue-600 dark:text-blue-400">
            匹配 {matchedCount} / {totalCount} 项接口
          </div>
        )}
      </div>

      {/* Body */}
      <div className="flex-1 overflow-y-auto py-1">{children}</div>

      {/* Optional Footer */}
      {footer}
    </div>
  )
}

interface ResizableSidebarLayoutProps {
  isOpen: boolean
  sidebarWidth: number
  onResize: (width: number) => void
  onCloseMobile: () => void
  sidebar: React.ReactNode
  children: React.ReactNode
}

/**
 * Full-height left-right split layout matching Workbench (App.tsx):
 * - Desktop: persistent resizable left sidebar with drag handle (double-click resets to 320px)
 * - Mobile (<1024px): slide-over drawer with dimmed backdrop
 */
export const ResizableSidebarLayout: React.FC<ResizableSidebarLayoutProps> = ({
  isOpen,
  sidebarWidth,
  onResize,
  onCloseMobile,
  sidebar,
  children,
}) => {
  const [isMobile, setIsMobile] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.innerWidth < 1024 : false
  )
  const [isDragging, setIsDragging] = useState(false)

  useEffect(() => {
    const handleResize = () => setIsMobile(window.innerWidth < 1024)
    handleResize()
    window.addEventListener('resize', handleResize)
    return () => window.removeEventListener('resize', handleResize)
  }, [])

  const handleMouseDown = (e: React.MouseEvent) => {
    e.preventDefault()
    const startX = e.clientX
    const startWidth = sidebarWidth
    const prevUserSelect = document.body.style.userSelect
    const prevCursor = document.body.style.cursor
    document.body.style.userSelect = 'none'
    document.body.style.cursor = 'col-resize'
    setIsDragging(true)

    const onMouseMove = (moveEvent: MouseEvent) => {
      onResize(startWidth + (moveEvent.clientX - startX))
    }
    const onMouseUp = () => {
      document.body.style.userSelect = prevUserSelect
      document.body.style.cursor = prevCursor
      setIsDragging(false)
      window.removeEventListener('mousemove', onMouseMove)
      window.removeEventListener('mouseup', onMouseUp)
    }
    window.addEventListener('mousemove', onMouseMove)
    window.addEventListener('mouseup', onMouseUp)
  }

  const drawerWidth = isMobile
    ? Math.min(340, typeof window !== 'undefined' ? window.innerWidth * 0.85 : 320)
    : sidebarWidth

  return (
    <div className="flex h-full w-full overflow-hidden relative">
      {isMobile && isOpen && (
        <div
          onClick={onCloseMobile}
          className="fixed inset-0 bg-slate-900/60 backdrop-blur-xs z-40 lg:hidden animate-in fade-in-50 duration-200"
          aria-hidden="true"
        />
      )}

      <aside
        style={{ width: isOpen ? drawerWidth : 0 }}
        className={`h-full shrink-0 overflow-hidden bg-white dark:bg-slate-900 ${
          isDragging ? 'transition-none' : 'transition-[width,opacity] duration-150 ease-out'
        } ${isOpen ? 'opacity-100' : 'opacity-0 pointer-events-none'} ${
          isMobile
            ? 'fixed inset-y-0 left-0 z-50 shadow-2xl border-r border-slate-200 dark:border-slate-800'
            : 'relative z-20'
        }`}
      >
        <div style={{ width: drawerWidth }} className="h-full">
          {sidebar}
        </div>
      </aside>

      {isOpen && (
        <div
          onMouseDown={handleMouseDown}
          onDoubleClick={() => onResize(320)}
          title="左右拖拽调整宽度，双击复位 320px"
          className="hidden lg:flex relative w-1 h-full cursor-col-resize items-center justify-center bg-slate-200/80 dark:bg-slate-800 hover:bg-blue-500/50 active:bg-blue-600 transition-colors z-30 shrink-0"
        />
      )}

      <div className="flex-1 h-full min-w-0 flex flex-col overflow-hidden relative">
        {children}
      </div>
    </div>
  )
}
