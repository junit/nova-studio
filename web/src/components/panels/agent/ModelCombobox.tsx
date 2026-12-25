import { useEffect, useRef, useState } from 'react'
import { Check, ChevronDown, Loader2, Search } from 'lucide-react'
import { Button } from '@/components/ui/button'

type Props = {
  value: string
  models: string[]
  onChange: (value: string) => void
  disabled: boolean
  invalid: boolean
  inputClassName: string
  fetching: boolean
  onFetch: () => void
  placeholder?: string
  fetchLabel?: string
  inputId?: string
  listboxId?: string
  describedBy?: string
}

// Unlike datalist, opening this control shows every fetched model, even when
// the configured model is absent from the provider's current list.
export function ModelCombobox({
  value,
  models,
  onChange,
  disabled,
  invalid,
  inputClassName,
  fetching,
  onFetch,
  placeholder = '输入或选择模型标识',
  fetchLabel = '获取模型列表',
  inputId = 'model-name',
  listboxId = 'settings-models',
  describedBy = 'model-choice-hint',
}: Props) {
  const rootRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [active, setActive] = useState(-1)
  const options = query ? models.filter((model) => model.toLowerCase().includes(query.toLowerCase())) : models
  const expanded = open && !disabled && models.length > 0

  useEffect(() => {
    const show = models.length > 0 && !!rootRef.current?.contains(document.activeElement)
    setOpen(show)
    setQuery('')
    setActive(-1)
    if (show) inputRef.current?.focus({ preventScroll: true })
  }, [models])

  useEffect(() => {
    if (!expanded) return
    const closeOutside = (event: PointerEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false)
    }
    document.addEventListener('pointerdown', closeOutside)
    return () => document.removeEventListener('pointerdown', closeOutside)
  }, [expanded])

  useEffect(() => {
    if (expanded && active >= 0) document.getElementById(`${listboxId}-option-${active}`)?.scrollIntoView({ block: 'nearest' })
  }, [expanded, active, query, listboxId])

  function showAll() {
    setQuery('')
    setActive(-1)
    setOpen(true)
  }

  function choose(name: string) {
    onChange(name)
    setOpen(false)
    setQuery('')
    inputRef.current?.focus({ preventScroll: true })
  }

  return (
    <div
      ref={rootRef}
      className="flex min-w-0 items-center gap-2"
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) setOpen(false)
      }}
      onKeyDown={(event) => {
        if (event.nativeEvent.isComposing) return
        if (event.key === 'Escape' && expanded) {
          event.preventDefault()
          event.stopPropagation()
          setOpen(false)
        }
      }}
    >
      <div className="relative min-w-0 flex-1">
        <Search
          aria-hidden="true"
          className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400 dark:text-slate-500"
        />
        <input
          ref={inputRef}
          id={inputId}
          role="combobox"
          aria-autocomplete="list"
          aria-expanded={expanded}
          aria-controls={listboxId}
          aria-activedescendant={expanded && active >= 0 && options[active] ? `${listboxId}-option-${active}` : undefined}
          aria-describedby={describedBy}
          aria-invalid={invalid}
          disabled={disabled}
          value={value}
          maxLength={256}
          autoComplete="off"
          spellCheck={false}
          placeholder={placeholder}
          className={`${inputClassName} pl-8 pr-9 font-mono`}
          onClick={showAll}
          onChange={(event) => {
            onChange(event.target.value)
            setQuery(event.target.value)
            setActive(-1)
            setOpen(true)
          }}
          onKeyDown={(event) => {
            if (event.nativeEvent.isComposing) return
            if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
              if (!models.length) return
              event.preventDefault()
              const nextOptions = expanded ? options : models
              if (!expanded) showAll()
              setActive((current) =>
                nextOptions.length
                  ? (event.key === 'ArrowDown'
                      ? expanded
                        ? current + 1
                        : 0
                      : expanded && current >= 0
                      ? current - 1 + nextOptions.length
                      : nextOptions.length - 1) % nextOptions.length
                  : -1,
              )
            } else if (event.key === 'Enter' && expanded) {
              event.preventDefault()
              if (active >= 0 && options[active]) choose(options[active])
              else setOpen(false)
            } else if (event.key === 'Tab') {
              setOpen(false)
            }
          }}
        />
        <button
          type="button"
          aria-label="展开模型列表"
          aria-controls={listboxId}
          aria-expanded={expanded}
          disabled={disabled || models.length === 0}
          onMouseDown={(event) => event.preventDefault()}
          onClick={() => {
            if (expanded) setOpen(false)
            else showAll()
            inputRef.current?.focus({ preventScroll: true })
          }}
          className="absolute inset-y-0 right-0 flex w-9 items-center justify-center rounded-r-xl text-slate-400 transition-colors hover:text-slate-700 focus-visible:outline-2 focus-visible:outline-blue-500 disabled:opacity-40 dark:text-slate-500 dark:hover:text-slate-200"
        >
          <ChevronDown className={`h-4 w-4 transition-transform ${expanded ? 'rotate-180' : ''}`} />
        </button>

        {expanded && (
          <div className="absolute inset-x-0 top-full z-30 mt-1.5 overflow-hidden rounded-xl border border-slate-200 bg-white shadow-lg shadow-slate-900/10 dark:border-slate-700 dark:bg-slate-900 dark:shadow-black/40">
            <div className="flex items-center justify-between border-b border-slate-100 bg-slate-50/80 px-3 py-1.5 text-[11px] text-slate-500 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-400">
              <span>{query ? `匹配 ${options.length} / ${models.length} 个模型` : `共 ${models.length} 个可选模型`}</span>
              <span>↑↓ 选择 · Enter 确认</span>
            </div>
            <ul id={listboxId} role="listbox" aria-label="可用模型" className="max-h-64 overflow-y-auto p-1.5 space-y-0.5">
              {options.map((name, index) => {
                const isSelected = name === value
                const isActive = active === index
                return (
                  <li
                    key={name}
                    id={`${listboxId}-option-${index}`}
                    role="option"
                    aria-selected={isSelected}
                    onMouseDown={(event) => event.preventDefault()}
                    onMouseEnter={() => setActive(index)}
                    onClick={() => choose(name)}
                    className={`flex cursor-pointer items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-xs font-mono break-all transition-colors ${
                      isSelected
                        ? 'bg-blue-50 text-blue-700 dark:bg-blue-950/50 dark:text-blue-300'
                        : isActive
                        ? 'bg-slate-100 text-slate-900 dark:bg-slate-800 dark:text-slate-100'
                        : 'text-slate-700 hover:bg-slate-100 dark:text-slate-300 dark:hover:bg-slate-800'
                    }`}
                  >
                    <span className="min-w-0 flex-1">{name}</span>
                    {isSelected && <Check aria-hidden="true" className="h-3.5 w-3.5 shrink-0 text-blue-600 dark:text-blue-400" />}
                  </li>
                )
              })}
            </ul>
            {options.length === 0 && (
              <p role="status" className="px-3 py-3 text-center text-xs text-slate-500 dark:text-slate-400">
                没有匹配模型，可继续使用手动输入的标识。
              </p>
            )}
          </div>
        )}
      </div>

      <Button
        type="button"
        variant="outline"
        size="sm"
        className="h-9 shrink-0 rounded-xl px-3 text-xs font-medium"
        disabled={disabled || fetching}
        onClick={() => {
          setOpen(false)
          inputRef.current?.focus({ preventScroll: true })
          onFetch()
        }}
      >
        {fetching && <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />}
        {fetching ? '获取中…' : fetchLabel}
      </Button>
    </div>
  )
}
