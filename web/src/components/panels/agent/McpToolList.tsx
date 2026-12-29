import { useEffect, useRef, useState } from 'react'
import { Search, X, ChevronRight } from 'lucide-react'
import { Button } from '@/components/ui/button'

export type ToolPolicy = { enabled?: boolean; risk?: string; require_approval?: boolean; schema_digest?: string }
export type ToolApprovalGrant = { schema_digest: string; granted_at: number }
export type McpTool = {
  name: string; title?: string; description?: string; inputSchema?: unknown; outputSchema?: unknown
  schema_digest?: string; needs_review?: boolean; policy?: ToolPolicy | null; approval_grant?: ToolApprovalGrant | null
}
type Props = {
  tools: McpTool[]; disabled: boolean; hasOtherCapabilities: boolean
  scopeHint?: string
  onPolicyChange: (name: string, change: ToolPolicy) => void
  onBatchPolicyChange?: (names: string[], change: ToolPolicy) => void
  onRevokeGrant?: (name: string) => void
}
type DetailTab = 'description' | 'parameters' | 'schema'
const pageSize = 20
const detailTabs: [DetailTab, string][] = [['description', '说明'], ['parameters', '参数'], ['schema', '完整定义']]
const control = 'h-9 rounded-md border border-slate-300 bg-white px-2 text-xs text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'
const muted = 'text-slate-600 dark:text-slate-400'
const object = (value: unknown): value is Record<string, unknown> => !!value && !Array.isArray(value) && typeof value === 'object'

export function schemaParameters(schema: unknown) {
  if (!object(schema) || !object(schema.properties)) return []
  const required = Array.isArray(schema.required) ? schema.required : []
  return Object.entries(schema.properties).map(([name, definition]) => {
    const item = object(definition) ? definition : {}
    const type = typeof item.type === 'string' ? item.type : Array.isArray(item.type) ? item.type.filter(value => typeof value === 'string').join(' | ')
      : typeof item.$ref === 'string' ? item.$ref : Array.isArray(item.anyOf) || Array.isArray(item.oneOf) || Array.isArray(item.allOf) ? '组合类型' : '未声明类型'
    return { name, type, required: required.includes(name), description: typeof item.description === 'string' ? item.description : '',
      hasDefault: Object.prototype.hasOwnProperty.call(item, 'default'), defaultValue: item.default, choices: Array.isArray(item.enum) ? item.enum : null }
  })
}

export function McpToolList({ tools, disabled, hasOtherCapabilities, scopeHint, onPolicyChange, onBatchPolicyChange, onRevokeGrant }: Props) {
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState('all')
  const [page, setPage] = useState(1)
  const [open, setOpen] = useState('')
  const [detailTab, setDetailTab] = useState<DetailTab>('description')
  const heading = useRef<HTMLHeadingElement>(null)
  const pageNavigation = useRef(false)
  // Policy edits must not reset search, pagination or the open details.
  const definitionKey = JSON.stringify(tools.map(tool => [tool.name, tool.schema_digest]))
  useEffect(() => { setPage(1); setOpen('') }, [definitionKey])
  useEffect(() => {
    if (!open) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation()
        setOpen('')
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [open])

  const needle = query.trim().toLocaleLowerCase()
  const filtered = tools.filter(tool => (!needle || [tool.name, tool.title, tool.description].some(value => value?.toLocaleLowerCase().includes(needle)))
    && (filter === 'all' || filter === 'enabled' && tool.policy?.enabled || filter === 'disabled' && !tool.policy?.enabled || filter === 'review' && tool.needs_review))
  const pageCount = Math.max(1, Math.ceil(filtered.length / pageSize))
  const currentPage = Math.min(page, pageCount)
  const start = (currentPage - 1) * pageSize
  const visible = filtered.slice(start, start + pageSize)
  const selected = tools.filter(tool => tool.policy?.enabled).length
  const activeTool = open ? tools.find(tool => tool.name === open) || null : null
  const activeParameters = activeTool && detailTab === 'parameters' ? schemaParameters(activeTool.inputSchema) : []
  const activeRisk = activeTool?.policy?.risk || 'write'
  const activeApproval = activeRisk !== 'read' || (activeTool?.policy?.require_approval ?? true)

  useEffect(() => {
    if (!pageNavigation.current) return
    pageNavigation.current = false
    heading.current?.focus({ preventScroll: true })
    heading.current?.scrollIntoView({ block: 'start', inline: 'nearest', behavior: 'instant' })
  }, [currentPage])
  function navigatePage(value: number) { pageNavigation.current = true; setPage(value); setOpen('') }
  function clearFilters() { setQuery(''); setFilter('all'); setPage(1); setOpen('') }
  function showDetails(name: string) { setOpen(value => value === name ? '' : name); setDetailTab('description') }

  function applyBatch(targetNames: string[], change: ToolPolicy) {
    if (disabled || !targetNames.length) return
    if (onBatchPolicyChange) { onBatchPolicyChange(targetNames, change); return }
    targetNames.forEach(name => onPolicyChange(name, change))
  }
  const filteredDisabled = filtered.filter(tool => !tool.policy?.enabled).map(tool => tool.name)
  const filteredEnabled = filtered.filter(tool => !!tool.policy?.enabled).map(tool => tool.name)

  return <section aria-label="可用工具" className="min-w-0 space-y-3">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <h4 ref={heading} tabIndex={-1} className="scroll-mt-3 text-sm font-medium outline-none focus-visible:ring-2 focus-visible:ring-blue-500">工具 · {tools.length}</h4>
      <div className="flex flex-wrap items-center gap-2">
        {!disabled && filtered.length > 0 && <>
          <Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-xs" disabled={!filteredDisabled.length} onClick={() => applyBatch(filteredDisabled, { enabled: true })}>全选当前筛选</Button>
          <Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-xs" disabled={!filteredEnabled.length} onClick={() => applyBatch(filteredEnabled, { enabled: false })}>取消当前筛选</Button>
        </>}
        <span className={'text-xs ' + muted}>已选 {selected} 项</span>
      </div>
    </div>
    <p className={'text-xs leading-5 ' + muted}>{scopeHint || '勾选此连接许可使用的工具，关联它的智能体共用此许可。下方可进一步设置当前智能体的工具范围。写入和删除操作仍需逐次确认。'}</p>
    {tools.length > 0 && <div className="flex flex-wrap gap-2">
      <div className="relative min-w-36 flex-1">
        <Search aria-hidden="true" className={'pointer-events-none absolute left-2.5 top-2.5 h-4 w-4 ' + muted} />
        <input type="search" aria-label="搜索 MCP 工具" placeholder="搜索名称或描述" className={control + ' w-full pl-8 pr-9 [&::-webkit-search-cancel-button]:appearance-none'} value={query} onChange={event => { setQuery(event.target.value); setPage(1); setOpen('') }} />
        {query && <button type="button" aria-label="清空工具搜索" className={'absolute right-0 top-0 flex h-9 w-9 cursor-pointer items-center justify-center rounded-md hover:text-slate-900 focus-visible:outline-2 focus-visible:outline-blue-500 dark:hover:text-slate-100 ' + muted} onClick={() => { setQuery(''); setPage(1); setOpen('') }}><X aria-hidden="true" className="h-3.5 w-3.5" /></button>}
      </div>
      <select aria-label="筛选 MCP 工具" className={control + ' cursor-pointer'} value={filter} onChange={event => { setFilter(event.target.value); setPage(1); setOpen('') }}>
        <option value="all">全部工具</option><option value="enabled">已选工具</option><option value="disabled">未选工具</option><option value="review">需重新检查</option>
      </select>
    </div>}
    {!tools.length ? <p className={'py-4 text-xs leading-5 ' + muted}>此服务没有提供工具。{hasOtherCapabilities ? '它提供了资源或提示，可供智能体按需读取。' : '请检查服务地址是否正确，或联系服务提供方。'}</p>
      : !filtered.length ? <div className="space-y-2 py-6 text-center">
        <p className={'text-xs ' + muted}>没有匹配的工具，试试其它名称或描述，或清除筛选。</p>
        <Button type="button" size="sm" variant="outline" onClick={clearFilters}>显示全部工具</Button>
      </div> : <>
        <div key={`${query}:${filter}:${currentPage}`} role="region" aria-label="MCP 工具目录" className="rounded-md border border-slate-200 dark:border-slate-700">
          <div aria-hidden="true" className={'grid grid-cols-[minmax(0,1fr)_2.75rem_3.75rem] gap-1 border-b border-slate-200 bg-slate-50 px-3 py-2 text-xs dark:border-slate-700 dark:bg-slate-900 ' + muted}><span>名称与描述</span><span className="text-center">使用</span><span className="text-center">详情</span></div>
          <ul className="divide-y divide-slate-200 dark:divide-slate-800">
            {visible.map(tool => {
              const expanded = open === tool.name
              const risk = tool.policy?.risk || 'write'
              const approval = risk !== 'read' || (tool.policy?.require_approval ?? true)
              return <li key={tool.name} data-mcp-tool={tool.name} className="min-w-0">
                <div className={`grid grid-cols-[minmax(0,1fr)_2.75rem_3.75rem] items-start gap-1 px-3 py-2.5 transition-colors hover:bg-slate-50 dark:hover:bg-slate-900/60 ${expanded ? 'bg-blue-50/40 dark:bg-blue-950/20' : ''}`}>
                  <div className="min-w-0 pr-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <p title={tool.title || tool.name} className="line-clamp-2 break-words text-[13px] font-medium leading-5 [overflow-wrap:anywhere]">{tool.title || tool.name}</p>
                      {tool.approval_grant && (
                        <span className="inline-flex items-center gap-1 rounded-full border border-emerald-200 bg-emerald-50 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/50 dark:text-emerald-300">
                          已始终允许
                          {onRevokeGrant && !disabled && (
                            <button
                              type="button"
                              aria-label={`撤销 ${tool.name} 的始终允许授权`}
                              onClick={event => { event.stopPropagation(); onRevokeGrant(tool.name) }}
                              className="cursor-pointer rounded-full hover:text-emerald-950 dark:hover:text-emerald-100"
                            >
                              <X aria-hidden="true" className="h-2.5 w-2.5" />
                            </button>
                          )}
                        </span>
                      )}
                    </div>
                    {tool.title && tool.title !== tool.name && <p className={'truncate font-mono text-[11px] leading-4 ' + muted} title={tool.name}>{tool.name}</p>}
                    <p className={'mt-0.5 line-clamp-2 break-words text-xs leading-[18px] [overflow-wrap:anywhere] ' + muted}>{tool.description || '服务商未提供说明，请在启用前核对用途。'}</p>
                    <p className={'mt-1 text-[11px] leading-4 ' + (tool.needs_review ? 'text-amber-700 dark:text-amber-400' : muted)}>{tool.needs_review ? '工具定义已变化，需重新检查' : approval ? '逐次确认' : '已确认只读 · 无需逐次确认'}</p>
                  </div>
                  <label className="flex min-h-8 cursor-pointer items-center justify-center has-disabled:cursor-default">
                    <input type="checkbox" aria-label={`启用工具 ${tool.name}`} className="h-4 w-4 cursor-pointer accent-blue-600 disabled:cursor-default" disabled={disabled} checked={!!tool.policy?.enabled} onChange={event => { if (!disabled) onPolicyChange(tool.name, { enabled: event.target.checked }) }} />
                  </label>
                  <Button type="button" variant={expanded ? 'secondary' : 'ghost'} size="sm" aria-label={`查看工具 ${tool.name} 详情`} aria-expanded={expanded} aria-haspopup="dialog" className="h-8 gap-0.5 px-1.5 text-xs" onClick={() => showDetails(tool.name)}>详情<ChevronRight aria-hidden="true" className="h-3 w-3" /></Button>
                </div>
              </li>
            })}
          </ul>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p role="status" className={'text-xs ' + muted}>显示 {start + 1}–{start + visible.length} / {filtered.length} 项{filtered.length !== tools.length ? `，共 ${tools.length} 项` : ''}</p>
          {pageCount > 1 && <nav aria-label="MCP 工具分页" className="flex items-center gap-2">
            <Button type="button" size="sm" variant="outline" aria-label="上一页工具" disabled={currentPage === 1} onClick={() => navigatePage(currentPage - 1)}>上一页</Button>
            <span className={'text-xs tabular-nums ' + muted}>{currentPage} / {pageCount}</span>
            <Button type="button" size="sm" variant="outline" aria-label="下一页工具" disabled={currentPage === pageCount} onClick={() => navigatePage(currentPage + 1)}>下一页</Button>
          </nav>}
        </div>
      </>}

    {/* Floating Tool Detail Dialog (never jumps list rows) */}
    {activeTool && (
      <div
        className="fixed inset-0 z-[70] flex items-center justify-center bg-slate-900/35 p-4 backdrop-blur-[1px]"
        onClick={() => setOpen('')}
      >
        <div
          role="dialog"
          aria-modal="true"
          aria-label={`${activeTool.name} 工具详情`}
          id={`mcp-tool-detail-${encodeURIComponent(activeTool.name)}`}
          className="flex max-h-[82vh] w-full max-w-xl flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xl dark:border-slate-700 dark:bg-slate-900"
          onClick={event => event.stopPropagation()}
        >
          <div className="flex shrink-0 items-start justify-between gap-3 border-b border-slate-200 px-4 py-3 dark:border-slate-800">
            <div className="min-w-0">
              <h5 className="break-words text-sm font-semibold text-slate-900 dark:text-slate-100">{activeTool.title || activeTool.name}</h5>
              <p className={'mt-0.5 break-all font-mono text-[11px] ' + muted}>{activeTool.name}</p>
            </div>
            <button
              type="button"
              aria-label="关闭工具详情"
              onClick={() => setOpen('')}
              className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200 cursor-pointer"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
          <div role="tablist" aria-label={`${activeTool.name} 工具详情`} className="flex shrink-0 gap-4 border-b border-slate-200 px-4 dark:border-slate-800">
            {detailTabs.map(([key, label]) => <button key={key} type="button" role="tab" id={`mcp-tool-${encodeURIComponent(activeTool.name)}-${key}`} aria-controls={`mcp-tool-body-${encodeURIComponent(activeTool.name)}`} aria-selected={detailTab === key} tabIndex={detailTab === key ? 0 : -1} className={`min-h-10 cursor-pointer border-b-2 text-xs font-medium focus-visible:outline-2 focus-visible:outline-blue-500 ${detailTab === key ? 'border-blue-600 text-blue-700 dark:border-blue-400 dark:text-blue-300' : 'border-transparent ' + muted}`} onClick={() => setDetailTab(key)} onKeyDown={event => {
              const direction = ['ArrowRight', 'ArrowDown'].includes(event.key) ? 1 : ['ArrowLeft', 'ArrowUp'].includes(event.key) ? -1 : 0
              if (!direction && !['Home', 'End'].includes(event.key)) return
              event.preventDefault()
              const index = event.key === 'Home' ? 0 : event.key === 'End' ? detailTabs.length - 1 : (detailTabs.findIndex(([tab]) => tab === key) + direction + detailTabs.length) % detailTabs.length
              setDetailTab(detailTabs[index][0]); event.currentTarget.parentElement?.querySelectorAll<HTMLButtonElement>('[role=tab]')[index]?.focus()
            }}>{label}</button>)}
          </div>
          <div role="tabpanel" id={`mcp-tool-body-${encodeURIComponent(activeTool.name)}`} aria-labelledby={`mcp-tool-${encodeURIComponent(activeTool.name)}-${detailTab}`} className="min-h-[160px] flex-1 overflow-y-auto p-4 text-xs leading-5">
            {detailTab === 'description' && <p className="whitespace-pre-wrap break-words [overflow-wrap:anywhere]">{activeTool.description || '服务商未提供说明，请在启用前核对用途。'}</p>}
            {detailTab === 'parameters' && (activeParameters.length ? <dl className="divide-y divide-slate-200 dark:divide-slate-800">{activeParameters.map(parameter => <div key={parameter.name} className="py-2 first:pt-0">
              <dt className="flex flex-wrap items-baseline gap-x-2 gap-y-1"><code className="break-all font-medium">{parameter.name}</code><span className={'break-all ' + muted}>{parameter.type}</span><span className={parameter.required ? 'text-rose-700 dark:text-rose-400' : muted}>{parameter.required ? '必填' : '可选'}</span></dt>
              {parameter.description && <dd className={'mt-1 whitespace-pre-wrap break-words [overflow-wrap:anywhere] ' + muted}>{parameter.description}</dd>}
              {parameter.hasDefault && <dd className={'mt-1 break-all ' + muted}>默认值：<code>{JSON.stringify(parameter.defaultValue)}</code></dd>}
              {parameter.choices && <dd className={'mt-1 break-all ' + muted}>可选值：<code>{JSON.stringify(parameter.choices)}</code></dd>}
            </div>)}</dl> : <p className={muted}>未声明顶层参数；引用、组合类型或其它约束请查看完整定义。</p>)}
            {detailTab === 'schema' && <div className="space-y-3"><h6 className="font-medium">输入定义</h6><pre className="whitespace-pre-wrap break-all rounded-lg bg-slate-50 p-3 font-mono text-[11px] leading-5 dark:bg-slate-950">{JSON.stringify(activeTool.inputSchema ?? {}, null, 2)}</pre>{activeTool.outputSchema !== undefined && <><h6 className="font-medium">输出定义</h6><pre className="whitespace-pre-wrap break-all rounded-lg bg-slate-50 p-3 font-mono text-[11px] leading-5 dark:bg-slate-950">{JSON.stringify(activeTool.outputSchema, null, 2)}</pre></>}</div>}
          </div>
          <div className="flex shrink-0 flex-wrap items-center justify-between gap-3 border-t border-slate-200 bg-slate-50/70 px-4 py-3 text-xs dark:border-slate-800 dark:bg-slate-950/40">
            <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
              <label className="flex flex-wrap items-center gap-2">调用权限<select aria-label={`${activeTool.name} 风险级别`} className={control + ' h-8 cursor-pointer disabled:cursor-default'} disabled={disabled} value={activeRisk} onChange={event => { if (!disabled) onPolicyChange(activeTool.name, { risk: event.target.value, require_approval: true }) }}><option value="read">已确认只读</option><option value="write">可能写入</option><option value="destructive">破坏性操作</option></select></label>
              <label className="flex min-h-8 cursor-pointer items-center gap-2 has-disabled:cursor-default"><input type="checkbox" aria-label={`${activeTool.name} 逐次确认`} className="accent-blue-600" checked={activeApproval} disabled={disabled || activeRisk !== 'read'} onChange={event => { if (!disabled && activeRisk === 'read') onPolicyChange(activeTool.name, { require_approval: event.target.checked }) }} />逐次确认</label>
            </div>
            <Button type="button" size="sm" variant="outline" onClick={() => setOpen('')}>完成</Button>
          </div>
        </div>
      </div>
    )}
  </section>
}
