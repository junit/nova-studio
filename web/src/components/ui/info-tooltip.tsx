import React from 'react'

export interface InfoTooltipRow {
  label: string
  value: string
}

interface InfoTooltipProps {
  title: string
  rows?: InfoTooltipRow[]
  note?: string
  align?: 'center' | 'left' | 'right'
  className?: string
  children: React.ReactNode
}

/**
 * Instant CSS-driven hover/focus explanation popover.
 * Replaces sluggish native HTML `title` + confusing `?` cursor-help badges.
 */
export const InfoTooltip: React.FC<InfoTooltipProps> = ({
  title,
  rows,
  note,
  align = 'center',
  className = '',
  children,
}) => {
  const alignClass =
    align === 'left'
      ? 'left-0'
      : align === 'right'
      ? 'right-0'
      : 'left-1/2 -translate-x-1/2'

  return (
    <span
      tabIndex={0}
      className={`group/tip relative inline-flex items-center rounded cursor-default focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-blue-400/70 ${className}`}
    >
      {children}
      <span
        role="tooltip"
        className={`pointer-events-none invisible absolute bottom-full mb-1.5 ${alignClass} z-50 w-max max-w-[270px] rounded-lg border border-slate-700/80 bg-slate-900/95 px-2.5 py-2 text-[11px] font-sans font-normal not-italic leading-snug text-slate-100 opacity-0 shadow-lg transition-all duration-100 scale-95 group-hover/tip:visible group-hover/tip:opacity-100 group-hover/tip:scale-100 group-focus-within/tip:visible group-focus-within/tip:opacity-100 group-focus-within/tip:scale-100 dark:bg-slate-800 dark:border-slate-600/80`}
      >
        <span className="block font-semibold text-white">{title}</span>
        {rows && rows.length > 0 && (
          <span className="mt-1 block space-y-0.5">
            {rows.map((row) => (
              <span key={row.label} className="flex items-center justify-between gap-3">
                <span className="text-slate-300">{row.label}</span>
                <span className="font-mono tabular-nums text-slate-100">{row.value}</span>
              </span>
            ))}
          </span>
        )}
        {note && (
          <span className="mt-1 block whitespace-pre-wrap text-[10px] leading-relaxed text-slate-300">
            {note}
          </span>
        )}
      </span>
    </span>
  )
}
