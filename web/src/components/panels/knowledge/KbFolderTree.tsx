import React, { useState } from 'react'
import {
  ChevronDown,
  ChevronRight,
  Folder,
  FolderOpen,
  FileStack,
  Pencil,
  PanelLeftClose,
} from 'lucide-react'
import type { KbFolderNode, KbFolderTree as KbFolderTreeData } from './types'

interface Props {
  tree: KbFolderTreeData
  selectedPath: string | null // null = all, '' = root (unfiled), 'a/b' = folder + descendants
  onSelect: (path: string | null) => void
  onRenameFolder: (node: KbFolderNode) => void
  onCollapse?: () => void
}

export const KbFolderTree: React.FC<Props> = ({
  tree,
  selectedPath,
  onSelect,
  onRenameFolder,
  onCollapse,
}) => {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({})

  const isExpanded = (path: string) => expanded[path] !== false

  const toggleExpand = (path: string, e: React.MouseEvent) => {
    e.stopPropagation()
    setExpanded((prev) => ({ ...prev, [path]: !isExpanded(path) }))
  }

  const renderNode = (node: KbFolderNode, depth: number) => {
    const active = selectedPath === node.path
    const hasChildren = node.children && node.children.length > 0
    const open = isExpanded(node.path)
    return (
      <div key={node.path}>
        <div
          style={{ paddingLeft: `${8 + depth * 12}px` }}
          className={`group flex items-center gap-1 rounded-lg pr-1.5 py-1.5 text-xs transition-colors cursor-pointer ${
            active
              ? 'bg-sky-50 font-semibold text-sky-700 dark:bg-sky-950/60 dark:text-sky-300'
              : 'text-slate-700 hover:bg-slate-100 dark:text-slate-300 dark:hover:bg-slate-800/70'
          }`}
          onClick={() => onSelect(node.path)}
          title={node.path}
        >
          {hasChildren ? (
            <button
              type="button"
              onClick={(e) => toggleExpand(node.path, e)}
              aria-label={open ? '折叠目录' : '展开目录'}
              className="shrink-0 rounded p-0.5 text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 cursor-pointer"
            >
              {open ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
            </button>
          ) : (
            <span className="w-4 shrink-0" />
          )}
          {open && hasChildren ? (
            <FolderOpen className="h-3.5 w-3.5 shrink-0 text-amber-500" />
          ) : (
            <Folder className="h-3.5 w-3.5 shrink-0 text-amber-500/90" />
          )}
          <span className="min-w-0 flex-1 truncate">{node.name}</span>
          <span className="shrink-0 rounded bg-slate-100 px-1 text-[10px] font-mono text-slate-500 group-hover:hidden dark:bg-slate-800 dark:text-slate-400">
            {node.total_count}
          </span>
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation()
              onRenameFolder(node)
            }}
            title="重命名目录"
            aria-label={`重命名目录 ${node.name}`}
            className="hidden shrink-0 rounded p-0.5 text-slate-400 hover:bg-slate-200 hover:text-slate-700 group-hover:inline-flex dark:hover:bg-slate-700 dark:hover:text-slate-100 cursor-pointer"
          >
            <Pencil className="h-3 w-3" />
          </button>
        </div>
        {hasChildren && open && (
          <div className="space-y-0.5">
            {node.children.map((child) => renderNode(child, depth + 1))}
          </div>
        )}
      </div>
    )
  }

  return (
    <aside className="flex flex-col rounded-2xl border border-slate-200 bg-white p-3 dark:border-slate-800 dark:bg-slate-900">
      <div className="mb-2 flex items-center justify-between gap-2 px-1">
        <span className="text-[11px] font-bold text-slate-700 dark:text-slate-200">目录层级</span>
        {onCollapse && (
          <button
            type="button"
            onClick={onCollapse}
            title="收起目录树"
            aria-label="收起目录树"
            className="rounded p-0.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 cursor-pointer"
          >
            <PanelLeftClose className="h-3.5 w-3.5" />
          </button>
        )}
      </div>
      <div className="space-y-0.5">
        <button
          type="button"
          onClick={() => onSelect(null)}
          className={`flex w-full items-center gap-1.5 rounded-lg px-2 py-1.5 text-xs transition-colors cursor-pointer ${
            selectedPath === null
              ? 'bg-sky-50 font-semibold text-sky-700 dark:bg-sky-950/60 dark:text-sky-300'
              : 'text-slate-700 hover:bg-slate-100 dark:text-slate-300 dark:hover:bg-slate-800/70'
          }`}
        >
          <FileStack className="h-3.5 w-3.5 shrink-0 text-sky-500" />
          <span className="min-w-0 flex-1 truncate text-left">全部文档</span>
          <span className="shrink-0 rounded bg-slate-100 px-1 text-[10px] font-mono text-slate-500 dark:bg-slate-800 dark:text-slate-400">
            {tree.total_count}
          </span>
        </button>

        {tree.root_count > 0 && (
          <button
            type="button"
            onClick={() => onSelect('')}
            className={`flex w-full items-center gap-1.5 rounded-lg px-2 py-1.5 text-xs transition-colors cursor-pointer ${
              selectedPath === ''
                ? 'bg-sky-50 font-semibold text-sky-700 dark:bg-sky-950/60 dark:text-sky-300'
                : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800/70'
            }`}
          >
            <Folder className="h-3.5 w-3.5 shrink-0 text-slate-400" />
            <span className="min-w-0 flex-1 truncate text-left">根目录（未归类）</span>
            <span className="shrink-0 rounded bg-slate-100 px-1 text-[10px] font-mono text-slate-500 dark:bg-slate-800 dark:text-slate-400">
              {tree.root_count}
            </span>
          </button>
        )}

        <div className="pt-1 space-y-0.5">
          {tree.folders.map((node) => renderNode(node, 0))}
        </div>
      </div>
    </aside>
  )
}
