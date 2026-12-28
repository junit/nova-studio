import React, { useEffect, useMemo, useRef, useState } from 'react'
import { ArrowRight, Brain, Check, ChevronDown, Cpu, Eye, Plus, Search, X } from 'lucide-react'
import { formatContextWindow } from '@/lib/model-registry'

export interface ModelSelectorOption {
  id: string
  model_name: string
  display_name?: string
  channel_name?: string
  provider?: string
  context_window?: number | null
  supports_vision?: boolean
  supports_reasoning?: boolean
  is_default?: boolean
  disabled?: boolean
}

interface ModelSelectorProps {
  value: string
  options: ModelSelectorOption[]
  onChange: (value: string) => void
  placeholder?: string
  emptyOptionLabel?: string
  emptyOptionSubtitle?: string
  allowClear?: boolean
  disabled?: boolean
  variant?: 'field' | 'compact'
  align?: 'left' | 'right'
  placement?: 'bottom' | 'top'
  headerHint?: string
  footerLabel?: string
  onFooterAction?: () => void
  ariaLabel?: string
  triggerTestId?: string
  highlighted?: boolean
  muted?: boolean
  className?: string
  popoverClassName?: string
  showSearchThreshold?: number
}

export const ModelSelector: React.FC<ModelSelectorProps> = ({
  value,
  options,
  onChange,
  placeholder = '选择模型',
  emptyOptionLabel,
  emptyOptionSubtitle,
  allowClear = false,
  disabled = false,
  variant = 'field',
  align = 'left',
  placement = 'bottom',
  headerHint,
  footerLabel,
  onFooterAction,
  ariaLabel,
  triggerTestId,
  highlighted = false,
  muted = false,
  className = '',
  popoverClassName = '',
  showSearchThreshold = 5,
}) => {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const rootRef = useRef<HTMLDivElement>(null)
  const searchRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    if (!open) return
    const handleOutside = (event: MouseEvent) => {
      if (rootRef.current && event.target && !rootRef.current.contains(event.target as Node)) {
        setOpen(false)
      }
    }
    const handleEsc = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation()
        setOpen(false)
      }
    }
    document.addEventListener('mousedown', handleOutside)
    document.addEventListener('keydown', handleEsc)
    return () => {
      document.removeEventListener('mousedown', handleOutside)
      document.removeEventListener('keydown', handleEsc)
    }
  }, [open])

  useEffect(() => {
    if (open) {
      setQuery('')
      window.setTimeout(() => searchRef.current?.focus(), 20)
    }
  }, [open])

  const selected = useMemo(
    () => options.find((item) => item.id === value) || null,
    [options, value],
  )

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    if (!q) return options
    return options.filter((item) => {
      return (
        item.model_name.toLowerCase().includes(q) ||
        (item.display_name || '').toLowerCase().includes(q) ||
        (item.channel_name || '').toLowerCase().includes(q) ||
        (item.provider || '').toLowerCase().includes(q)
      )
    })
  }, [options, query])

  const grouped = useMemo(() => {
    const map = new Map<string, ModelSelectorOption[]>()
    for (const item of filtered) {
      const group = (item.channel_name || item.provider || '其他渠道').trim()
      const list = map.get(group) || []
      list.push(item)
      map.set(group, list)
    }
    return Array.from(map.entries())
  }, [filtered])

  const displayTitle = selected
    ? (selected.display_name || '').trim() || selected.model_name
    : emptyOptionLabel && !value
    ? emptyOptionLabel
    : placeholder

  const ctxLabel = selected ? formatContextWindow(selected.context_window) : ''

  const handleSelect = (nextValue: string) => {
    onChange(nextValue)
    setOpen(false)
  }

  return (
    <div ref={rootRef} className={`relative ${variant === 'field' ? 'w-full' : ''} ${className}`}>
      {variant === 'compact' ? (
        <button
          type="button"
          data-composer-model-trigger={triggerTestId === 'composer-model' ? 'true' : undefined}
          data-testid={triggerTestId}
          aria-label={ariaLabel || placeholder}
          aria-expanded={open}
          disabled={disabled}
          title={selected ? `${displayTitle} (${selected.model_name})` : displayTitle}
          onClick={() => setOpen((prev) => !prev)}
          className={`h-7 px-2 rounded-lg border text-[11px] flex items-center gap-1 transition-colors cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed max-w-[108px] @[440px]:max-w-[156px] @[620px]:max-w-[220px] min-w-0 ${
            highlighted
              ? 'border-blue-200 dark:border-blue-800 bg-blue-50/70 dark:bg-blue-950/50 text-blue-700 dark:text-blue-300'
              : 'border-transparent hover:border-slate-200 dark:hover:border-slate-700 hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-600 dark:text-slate-300'
          }`}
        >
          <Cpu className="h-3 w-3 shrink-0 opacity-80" />
          <span className="truncate font-mono">{selected ? displayTitle : placeholder}</span>
          <ChevronDown className="h-3 w-3 shrink-0 opacity-60" />
        </button>
      ) : (
        <button
          type="button"
          data-testid={triggerTestId}
          aria-label={ariaLabel || placeholder}
          aria-expanded={open}
          disabled={disabled}
          onClick={() => setOpen((prev) => !prev)}
          className={`flex h-9 w-full cursor-pointer items-center justify-between gap-2 rounded-xl border px-3 text-left text-xs transition-colors focus-visible:border-blue-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/20 disabled:cursor-not-allowed disabled:opacity-60 ${
            muted
              ? 'border-slate-200/80 bg-slate-50 text-slate-500 hover:border-slate-300 dark:border-slate-800 dark:bg-slate-900/70 dark:text-slate-400 dark:hover:border-slate-700'
              : 'border-slate-200 bg-white text-slate-900 hover:border-slate-300 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:hover:border-slate-600'
          }`}
        >
          <div className="flex min-w-0 items-center gap-2">
            <span className={`truncate ${selected ? 'font-medium' : 'text-slate-500 dark:text-slate-400'}`}>
              {displayTitle}
            </span>
            {selected && selected.display_name && (
              <span className="hidden truncate font-mono text-[10px] text-slate-400 sm:inline">
                {selected.model_name}
              </span>
            )}
            {selected && ctxLabel && (
              <span className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-500 dark:bg-slate-800 dark:text-slate-400">
                {ctxLabel}
              </span>
            )}
          </div>
          <div className="flex shrink-0 items-center gap-1">
            {allowClear && value && !disabled && (
              <span
                role="button"
                aria-label="清空选择"
                onClick={(e) => {
                  e.stopPropagation()
                  onChange('')
                }}
                className="rounded p-0.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200"
              >
                <X className="h-3 w-3" />
              </span>
            )}
            <ChevronDown className="h-3.5 w-3.5 text-slate-400" />
          </div>
        </button>
      )}

      {open && (
        <div
          role="listbox"
          className={`absolute z-[60] max-w-[calc(100vw-24px)] overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xl ring-1 ring-slate-900/5 dark:border-slate-700 dark:bg-slate-900 dark:ring-white/10 ${
            variant === 'field' ? 'w-full min-w-[280px]' : 'w-80'
          } ${
            placement === 'top' ? 'bottom-full mb-2' : 'top-full mt-1.5'
          } ${align === 'right' ? 'right-0' : 'left-0'} ${popoverClassName}`}
        >
          {headerHint && (
            <div className="border-b border-slate-100 px-3 py-1.5 text-[10px] text-slate-500 dark:border-slate-800 dark:text-slate-400">
              {headerHint}
            </div>
          )}

          {options.length >= showSearchThreshold && (
            <div className="border-b border-slate-100 p-2 dark:border-slate-800">
              <div className="relative">
                <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
                <input
                  ref={searchRef}
                  type="text"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="搜索模型名或渠道..."
                  className="h-7 w-full rounded-lg border border-slate-200 bg-slate-50 pl-8 pr-2 text-xs text-slate-800 placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:bg-white focus-visible:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                />
              </div>
            </div>
          )}

          <div className="max-h-72 overflow-y-auto p-1.5 space-y-1 text-xs">
            {emptyOptionLabel && !query.trim() && (
              <button
                type="button"
                role="option"
                aria-selected={!value}
                onClick={() => handleSelect('')}
                className={`flex w-full cursor-pointer items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-left transition-colors ${
                  !value
                    ? 'bg-blue-50 font-medium text-blue-700 dark:bg-blue-950/50 dark:text-blue-300'
                    : 'text-slate-700 hover:bg-slate-100 dark:text-slate-200 dark:hover:bg-slate-800'
                }`}
              >
                <div className="min-w-0">
                  <div className="truncate">{emptyOptionLabel}</div>
                  {emptyOptionSubtitle && (
                    <div className="truncate font-mono text-[10px] text-slate-400">
                      {emptyOptionSubtitle}
                    </div>
                  )}
                </div>
                {!value && <Check className="h-3.5 w-3.5 shrink-0 text-blue-600 dark:text-blue-400" />}
              </button>
            )}

            {grouped.length === 0 ? (
              <div className="px-3 py-5 text-center text-[11px] text-slate-400">
                {options.length === 0 ? '模型库中暂无可选模型' : '没有匹配的模型'}
              </div>
            ) : (
              grouped.map(([groupName, items]) => (
                <div key={groupName} className="pt-1 first:pt-0">
                  <div className="px-2 py-0.5 text-[10px] font-semibold text-slate-400 dark:text-slate-500">
                    {groupName}
                  </div>
                  {items.map((item) => {
                    const isSelected = item.id === value
                    const itemLabel = (item.display_name || '').trim() || item.model_name
                    const itemCtx = formatContextWindow(item.context_window)
                    return (
                      <button
                        key={item.id}
                        type="button"
                        role="option"
                        aria-selected={isSelected}
                        disabled={item.disabled}
                        onClick={() => handleSelect(item.id)}
                        className={`flex w-full cursor-pointer items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-left transition-colors disabled:opacity-50 ${
                          isSelected
                            ? 'bg-blue-50 font-medium text-blue-700 dark:bg-blue-950/50 dark:text-blue-300'
                            : 'text-slate-700 hover:bg-slate-100 dark:text-slate-200 dark:hover:bg-slate-800'
                        }`}
                      >
                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-1.5">
                            <span className="truncate font-mono text-[11px]">{itemLabel}</span>
                            {item.is_default && (
                              <span className="shrink-0 rounded bg-emerald-50 px-1 text-[9px] font-medium text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300">
                                默认
                              </span>
                            )}
                            {item.supports_vision && (
                              <span title="支持视觉" className="shrink-0 text-violet-500">
                                <Eye className="h-3 w-3" />
                              </span>
                            )}
                            {item.supports_reasoning && (
                              <span title="支持思考" className="shrink-0 text-indigo-500">
                                <Brain className="h-3 w-3" />
                              </span>
                            )}
                          </div>
                          {item.display_name && (
                            <div className="truncate font-mono text-[10px] text-slate-400">
                              {item.model_name}
                            </div>
                          )}
                        </div>
                        <div className="flex shrink-0 items-center gap-1.5">
                          {itemCtx && (
                            <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-500 dark:bg-slate-800 dark:text-slate-400">
                              {itemCtx}
                            </span>
                          )}
                          {isSelected && <Check className="h-3.5 w-3.5 text-blue-600 dark:text-blue-400" />}
                        </div>
                      </button>
                    )
                  })}
                </div>
              ))
            )}
          </div>

          {onFooterAction && (
            <button
              type="button"
              onClick={() => {
                setOpen(false)
                onFooterAction()
              }}
              className="flex w-full cursor-pointer items-center justify-between border-t border-slate-100 px-3 py-2 text-[11px] text-blue-600 transition-colors hover:bg-blue-50/70 dark:border-slate-800 dark:text-blue-400 dark:hover:bg-blue-950/40"
            >
              <span className="inline-flex items-center gap-1.5">
                <Plus className="h-3 w-3" />
                {footerLabel || '去模型库添加模型'}
              </span>
              <ArrowRight className="h-3 w-3" />
            </button>
          )}
        </div>
      )}
    </div>
  )
}
