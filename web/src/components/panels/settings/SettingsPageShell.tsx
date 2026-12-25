import React from 'react'

export interface SettingsPageTab {
  id: string
  label: string
  count?: number
  Icon?: React.ComponentType<{ className?: string }>
}

export interface SettingsPageShellProps {
  title: string
  description?: React.ReactNode
  leading?: React.ReactNode
  badge?: React.ReactNode
  meta?: React.ReactNode
  actions?: React.ReactNode
  tabs?: SettingsPageTab[]
  activeTab?: string
  onTabChange?: (tabId: string) => void
  footer?: React.ReactNode
  maxWidthClass?: string
  children: React.ReactNode
}

export const SettingsPageShell: React.FC<SettingsPageShellProps> = ({
  title,
  description,
  leading,
  badge,
  meta,
  actions,
  tabs,
  activeTab,
  onTabChange,
  footer,
  maxWidthClass = 'max-w-5xl',
  children,
}) => {
  return (
    <div className="flex h-full min-h-0 flex-col bg-slate-50/60 dark:bg-slate-950">
      <div className="flex-1 min-h-0 overflow-y-auto px-4 py-5 sm:px-6 sm:py-6 lg:px-8">
        <div className={`mx-auto w-full ${maxWidthClass} space-y-5`}>
          {/* Lightweight Page Header */}
          <div className="flex flex-wrap items-start justify-between gap-4">
            <div className="flex min-w-0 flex-1 items-start gap-3">
              {leading && <div className="shrink-0 pt-0.5">{leading}</div>}
              <div className="min-w-0 flex-1 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <h2 className="text-base font-semibold tracking-tight text-slate-900 dark:text-slate-100">
                    {title}
                  </h2>
                  {badge}
                </div>
                {description && (
                  <p className="text-xs leading-relaxed text-slate-500 dark:text-slate-400">
                    {description}
                  </p>
                )}
                {meta && (
                  <div className="pt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                    {meta}
                  </div>
                )}
              </div>
            </div>
            {actions && (
              <div className="flex shrink-0 flex-wrap items-center gap-2">
                {actions}
              </div>
            )}
          </div>

          {/* Unified Underline Sub-Tabs */}
          {tabs && tabs.length > 0 && (
            <div
              role="tablist"
              className="flex items-center gap-5 overflow-x-auto overflow-y-hidden border-b border-slate-200 dark:border-slate-800 [scrollbar-width:none] [-ms-overflow-style:none] [&::-webkit-scrollbar]:hidden"
            >
              {tabs.map(({ id, label, count, Icon }) => {
                const active = activeTab === id
                return (
                  <button
                    key={id}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    onClick={() => onTabChange?.(id)}
                    className={`relative inline-flex shrink-0 cursor-pointer items-center gap-1.5 pb-2.5 text-xs font-medium transition-colors ${
                      active
                        ? 'text-blue-700 dark:text-blue-300'
                        : 'text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'
                    }`}
                  >
                    {Icon && <Icon className="h-3.5 w-3.5" />}
                    <span>{label}</span>
                    {typeof count === 'number' && (
                      <span className="rounded-full bg-slate-200/70 px-1.5 py-0.5 text-[10px] tabular-nums text-slate-600 dark:bg-slate-800 dark:text-slate-400">
                        {count}
                      </span>
                    )}
                    {active && (
                      <span
                        aria-hidden="true"
                        className="pointer-events-none absolute inset-x-0 bottom-0 h-0.5 rounded-full bg-blue-600 dark:bg-blue-400"
                      />
                    )}
                  </button>
                )
              })}
            </div>
          )}

          {/* Body Content */}
          {children}
        </div>
      </div>

      {footer}
    </div>
  )
}

export interface SettingsStickyFooterProps {
  status: React.ReactNode
  actions: React.ReactNode
  maxWidthClass?: string
}

export const SettingsStickyFooter: React.FC<SettingsStickyFooterProps> = ({
  status,
  actions,
  maxWidthClass = 'max-w-5xl',
}) => {
  return (
    <div className="shrink-0 border-t border-slate-200 bg-white/95 px-4 py-3 backdrop-blur-xs dark:border-slate-800 dark:bg-slate-900/95 sm:px-6 lg:px-8">
      <div className={`mx-auto flex w-full ${maxWidthClass} flex-wrap items-center justify-between gap-3`}>
        <div aria-live="polite" className="min-w-0 flex-1 text-xs">
          {status}
        </div>
        <div className="ml-auto flex items-center gap-2">
          {actions}
        </div>
      </div>
    </div>
  )
}

export interface FilterSegmentedOption<T extends string> {
  value: T
  label: string
  count?: number
}

export interface FilterSegmentedBarProps<T extends string> {
  options: ReadonlyArray<FilterSegmentedOption<NoInfer<T>>>
  value: T
  onChange: (val: NoInfer<T>) => void
  size?: 'sm' | 'md'
  ariaLabel?: string
}

export function FilterSegmentedBar<T extends string>({
  options,
  value,
  onChange,
  size = 'md',
  ariaLabel,
}: FilterSegmentedBarProps<T>) {
  const isSm = size === 'sm'
  return (
    <div
      role="tablist"
      aria-label={ariaLabel}
      className="inline-flex flex-wrap items-center gap-0.5 rounded-lg border border-slate-200/80 bg-slate-100/80 p-0.5 dark:border-slate-800 dark:bg-slate-800/80"
    >
      {options.map((opt) => {
        const active = opt.value === value
        return (
          <button
            key={opt.value}
            type="button"
            role="tab"
            aria-selected={active}
            onClick={() => onChange(opt.value)}
            className={`inline-flex cursor-pointer items-center gap-1.5 rounded-md font-medium transition-colors whitespace-nowrap ${
              isSm ? 'px-2 py-0.5 text-[11px]' : 'px-2.5 py-1 text-xs'
            } ${
              active
                ? 'bg-white text-blue-600 font-semibold shadow-2xs dark:bg-slate-900 dark:text-blue-400'
                : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'
            }`}
          >
            <span>{opt.label}</span>
            {typeof opt.count === 'number' && (
              <span
                className={
                  active
                    ? 'rounded-full bg-blue-50 px-1.5 text-[10px] tabular-nums text-blue-600 dark:bg-blue-950/60 dark:text-blue-300'
                    : 'rounded-full px-1 text-[10px] tabular-nums text-slate-400 dark:text-slate-500'
                }
              >
                {opt.count}
              </span>
            )}
          </button>
        )
      })}
    </div>
  )
}
