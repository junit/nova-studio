import React from 'react'

/**
 * Single source of truth for the workbench 6-column fixed grid:
 * 启用 (28px) | 参数名 (228/240px) | 类型 (72px) | 参数值 (flex) | 说明 (lg+ flex) | 操作 (52px)
 */
export const WORKBENCH_PARAM_GRID_COLS =
  'grid grid-cols-[28px_minmax(0,1fr)] sm:grid-cols-[28px_228px_72px_minmax(0,1fr)_52px] lg:grid-cols-[28px_240px_72px_minmax(220px,1.3fr)_minmax(150px,0.85fr)_52px] items-center gap-x-2 px-2.5'

export function formatParamTypeBadge(rawType?: string, format?: string): string {
  const t = (rawType || '').trim().toLowerCase()
  if (t === 'null') return 'null'
  if (t === 'int' || t === 'integer' || t.includes('int64') || t.includes('uint')) return 'int'
  if (t === 'num' || t === 'number' || t === 'float' || t === 'double') return 'num'
  if (t === 'bool' || t === 'boolean') return 'bool'
  if (t.includes('array') || t.includes('list') || (rawType || '').trim().endsWith('[]')) {
    return 'array'
  }
  if (t === 'object' || t === 'map' || t === 'record') return 'object'
  if (t === 'file' || t === 'binary') return 'file'
  if (t === 'string' || t === 'text' || !t) {
    return format ? `str·${format}` : 'string'
  }
  return rawType!.trim()
}

export interface ParamTypePillProps {
  type?: string
  format?: string
  title?: string
}

export const ParamTypePill: React.FC<ParamTypePillProps> = ({ type, format, title }) => {
  const label = formatParamTypeBadge(type, format)
  return (
    <span
      title={title || (format ? `${type || 'string'} (${format})` : type || 'string')}
      className="inline-block font-mono text-[10px] leading-tight px-1.5 py-0.5 rounded bg-slate-100/90 dark:bg-slate-800/90 text-slate-500 dark:text-slate-400 truncate max-w-full"
    >
      {label}
    </span>
  )
}

export interface ParamGridTableProps {
  children: React.ReactNode
  subtle?: boolean
  className?: string
}

export const ParamGridTable: React.FC<ParamGridTableProps> = ({
  children,
  subtle = false,
  className = '',
}) => {
  return (
    <div
      className={`rounded-xl border border-slate-200 dark:border-slate-800 overflow-hidden ${
        subtle ? 'bg-slate-50/40 dark:bg-slate-900/50' : 'bg-white dark:bg-slate-900'
      } ${className}`}
    >
      <div
        className={`hidden sm:grid ${WORKBENCH_PARAM_GRID_COLS} py-1.5 bg-slate-50/50 dark:bg-slate-900/80 border-b border-slate-200/80 dark:border-slate-800 text-[10px] font-semibold tracking-wider text-slate-400 dark:text-slate-500`}
      >
        <span className="text-center">启用</span>
        <span>参数名</span>
        <span>类型</span>
        <span>参数值</span>
        <span className="hidden lg:inline">说明</span>
        <span className="text-right">操作</span>
      </div>
      <div className="divide-y divide-slate-100 dark:divide-slate-800/80">{children}</div>
    </div>
  )
}

export interface ParamGridRowProps {
  enabledSlot: React.ReactNode
  nameSlot: React.ReactNode
  typeSlot: React.ReactNode
  valueSlot: React.ReactNode
  descSlot?: React.ReactNode
  actionSlot?: React.ReactNode
  dimmed?: boolean
  highlighted?: boolean
  className?: string
}

export const ParamGridRow: React.FC<ParamGridRowProps> = ({
  enabledSlot,
  nameSlot,
  typeSlot,
  valueSlot,
  descSlot,
  actionSlot,
  dimmed = false,
  highlighted = false,
  className = '',
}) => {
  return (
    <div
      className={`${WORKBENCH_PARAM_GRID_COLS} py-1.5 gap-y-1.5 text-[11px] transition-colors ${
        highlighted
          ? 'bg-blue-50/30 dark:bg-blue-950/15'
          : 'hover:bg-slate-50/60 dark:hover:bg-slate-850/40'
      } ${dimmed ? 'opacity-55' : ''} ${className}`}
    >
      <div className="flex items-center justify-center">{enabledSlot}</div>
      <div className="min-w-0 flex items-center gap-1">{nameSlot}</div>
      <div className="hidden sm:flex items-center min-w-0">{typeSlot}</div>
      <div className="col-start-2 sm:col-start-auto min-w-0">{valueSlot}</div>
      <div className="hidden lg:flex items-center min-w-0 text-[11px] text-slate-500 dark:text-slate-400">
        {descSlot ?? <span className="text-slate-300 dark:text-slate-600">—</span>}
      </div>
      <div className="hidden sm:flex items-center justify-end gap-1 min-w-0">
        {actionSlot ?? null}
      </div>
    </div>
  )
}
