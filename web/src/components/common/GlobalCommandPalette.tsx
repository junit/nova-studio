import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  Activity,
  BookOpen,
  Bot,
  Database,
  Layers,
  Moon,
  Search,
  Settings,
  Sun,
  Terminal,
} from 'lucide-react'
import { SETTINGS_NAV_ITEMS } from '@/components/panels/settings/settingsNavMeta'
import { useApiStore } from '@/stores/apiStore'
import { writeAppStorage } from '@/lib/storage'

export type MainNavTab = 'sandbox' | 'docs' | 'batch' | 'agent' | 'knowledge' | 'settings'

interface PaletteItem {
  id: string
  group: '工作区' | '系统配置' | '智能助手' | '快捷操作'
  label: string
  hint?: string
  keywords?: string
  icon: React.ReactNode
  onSelect: () => void
}

interface BotOption {
  id: string
  name: string
  avatar?: string
  description?: string
}

export interface GlobalCommandPaletteProps {
  activeTab: MainNavTab
  onSelectTab: (tab: MainNavTab) => void
  isDark: boolean
  onToggleTheme: () => void
}

const SETTINGS_ITEMS = SETTINGS_NAV_ITEMS.map((item) => ({
  section: item.id,
  label: item.label,
  hint: item.description,
  keywords: item.keywords,
  Icon: item.Icon,
}))

export const GlobalCommandPalette: React.FC<GlobalCommandPaletteProps> = ({
  activeTab,
  onSelectTab,
  isDark,
  onToggleTheme,
}) => {
  const setSettingsTarget = useApiStore((state) => state.setSettingsTarget)
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [selectedIndex, setSelectedIndex] = useState(0)
  const [bots, setBots] = useState<BotOption[]>([])
  const inputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        if (!open && document.querySelector('[role="dialog"], [aria-modal="true"], dialog[open]')) return
        e.preventDefault()
        setOpen((prev) => !prev)
      } else if (e.key === 'Escape' && open) {
        e.preventDefault()
        setOpen(false)
      }
    }
    const onOpenEvent = () => setOpen(true)
    window.addEventListener('keydown', onKeyDown)
    window.addEventListener('nova:open-command-palette', onOpenEvent)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      window.removeEventListener('nova:open-command-palette', onOpenEvent)
    }
  }, [open])

  useEffect(() => {
    if (!open) return
    setQuery('')
    setSelectedIndex(0)
    const id = window.setTimeout(() => inputRef.current?.focus(), 20)
    const controller = new AbortController()
    fetch('/api/agent/bots', { cache: 'no-store', signal: controller.signal })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (controller.signal.aborted) return
        if (Array.isArray(data?.bots)) {
          setBots(
            data.bots
              .filter((b: any) => b && typeof b.id === 'string')
              .map((b: any) => ({
                id: String(b.id),
                name: String(b.name || b.id),
                avatar: b.avatar ? String(b.avatar) : undefined,
                description: b.description ? String(b.description) : undefined,
              })),
          )
        }
      })
      .catch(() => undefined)
    return () => {
      window.clearTimeout(id)
      controller.abort()
    }
  }, [open])

  const items = useMemo<PaletteItem[]>(() => {
    const list: PaletteItem[] = [
      {
        id: 'tab:sandbox',
        group: '工作区',
        label: '接口调试',
        hint: '单接口调试与请求测试',
        keywords: 'api sandbox debug',
        icon: <Terminal className="h-4 w-4 text-blue-500" />,
        onSelect: () => onSelectTab('sandbox'),
      },
      {
        id: 'tab:docs',
        group: '工作区',
        label: '文档中心',
        hint: '浏览 API 规范与参数说明',
        keywords: 'docs openapi',
        icon: <BookOpen className="h-4 w-4 text-emerald-500" />,
        onSelect: () => onSelectTab('docs'),
      },
      {
        id: 'tab:batch',
        group: '工作区',
        label: '批量调用',
        hint: '并发批量执行与导出结果',
        keywords: 'batch',
        icon: <Layers className="h-4 w-4 text-indigo-500" />,
        onSelect: () => onSelectTab('batch'),
      },
      {
        id: 'tab:agent',
        group: '工作区',
        label: '智能助手',
        hint: '对话协作、沙箱执行与浏览器操作',
        keywords: 'agent bot chat',
        icon: <Bot className="h-4 w-4 text-blue-600" />,
        onSelect: () => onSelectTab('agent'),
      },
      {
        id: 'tab:knowledge',
        group: '工作区',
        label: '共享知识库',
        hint: '管理跨智能体复用的通用文档与手册',
        keywords: 'knowledge kb rag wiki docs',
        icon: <Database className="h-4 w-4 text-sky-500" />,
        onSelect: () => onSelectTab('knowledge'),
      },
      {
        id: 'tab:settings',
        group: '工作区',
        label: '系统配置',
        hint: '平台服务、模型与安全设置',
        keywords: 'settings config',
        icon: <Settings className="h-4 w-4 text-slate-500" />,
        onSelect: () => onSelectTab('settings'),
      },
      ...SETTINGS_ITEMS.map(({ section, label, hint, keywords, Icon }) => ({
        id: `settings:${section}`,
        group: '系统配置' as const,
        label,
        hint,
        keywords: `settings ${section}${keywords ? ` ${keywords}` : ''}`,
        icon: <Icon className="h-4 w-4 text-slate-500" />,
        onSelect: () => {
          setSettingsTarget({ section })
          onSelectTab('settings')
        },
      })),
      {
        id: 'settings:tracing',
        group: '系统配置' as const,
        label: '链路追踪 (OTLP / Langfuse)',
        hint: '配置 Agent 耗时、工具调用与 Token 遥测导出',
        keywords: 'settings tracing langfuse otlp observability 可观测 链路追踪',
        icon: <Activity className="h-4 w-4 text-slate-500" />,
        onSelect: () => {
          setSettingsTarget({ section: 'evals', subTab: 'tracing' })
          onSelectTab('settings')
        },
      },
      ...bots.map((bot) => ({
        id: `bot:${bot.id}`,
        group: '智能助手' as const,
        label: bot.name,
        hint: bot.description || bot.id,
        keywords: `bot agent ${bot.id}`,
        icon: <span className="text-base leading-none">{bot.avatar || '🤖'}</span>,
        onSelect: () => {
          try {
            if (typeof localStorage !== 'undefined') {
              writeAppStorage(localStorage, 'agent_active_bot_id', bot.id)
            }
          } catch {
            // Ignore storage errors.
          }
          onSelectTab('agent')
          window.dispatchEvent(new CustomEvent('nova:select-bot', { detail: { botId: bot.id } }))
        },
      })),
      ...(activeTab === 'agent'
        ? [
            {
              id: 'action:history-search',
              group: '快捷操作' as const,
              label: '检索当前助手历史会话',
              hint: '跨话题搜索过往排障与结论',
              keywords: 'search history chat',
              icon: <Search className="h-4 w-4 text-emerald-500" />,
              onSelect: () => {
                window.dispatchEvent(new CustomEvent('nova:open-history-search'))
              },
            },
          ]
        : []),
      {
        id: 'action:toggle-theme',
        group: '快捷操作',
        label: isDark ? '切换为明亮模式' : '切换为深色模式',
        hint: '即时切换全局明暗主题',
        keywords: 'theme dark light mode',
        icon: isDark ? <Sun className="h-4 w-4 text-amber-400" /> : <Moon className="h-4 w-4 text-indigo-500" />,
        onSelect: onToggleTheme,
      },
    ]
    return list
  }, [activeTab, bots, isDark, onSelectTab, onToggleTheme, setSettingsTarget])

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    if (!q) return items
    return items.filter((item) =>
      `${item.group} ${item.label} ${item.hint || ''} ${item.keywords || ''}`.toLowerCase().includes(q),
    )
  }, [items, query])

  useEffect(() => {
    setSelectedIndex(0)
  }, [query])

  if (!open) return null

  const executeItem = (item: PaletteItem | undefined) => {
    if (!item) return
    setOpen(false)
    item.onSelect()
  }

  const handleInputKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      setSelectedIndex((prev) => (filtered.length ? (prev + 1) % filtered.length : 0))
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      setSelectedIndex((prev) => (filtered.length ? (prev - 1 + filtered.length) % filtered.length : 0))
    } else if (e.key === 'Enter') {
      e.preventDefault()
      executeItem(filtered[selectedIndex])
    } else if (e.key === 'Escape') {
      e.preventDefault()
      setOpen(false)
    }
  }

  const grouped: Array<{ group: PaletteItem['group']; entries: Array<{ item: PaletteItem; index: number }> }> = []
  filtered.forEach((item, index) => {
    const last = grouped[grouped.length - 1]
    if (last && last.group === item.group) {
      last.entries.push({ item, index })
    } else {
      grouped.push({ group: item.group, entries: [{ item, index }] })
    }
  })

  return (
    <div
      className="fixed inset-0 z-[100] flex items-start justify-center pt-[12vh] px-4 bg-slate-950/45 backdrop-blur-xs"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) setOpen(false)
      }}
      role="dialog"
      aria-modal="true"
      aria-label="全局命令面板"
    >
      <div className="w-full max-w-lg rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-2xl overflow-hidden">
        <div className="flex items-center gap-2.5 px-4 py-3 border-b border-slate-100 dark:border-slate-800">
          <Search className="h-4 w-4 text-slate-400 shrink-0" />
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={handleInputKeyDown}
            placeholder="跳转工作区、系统配置、切换助手或执行操作…"
            className="flex-1 bg-transparent text-sm text-slate-900 dark:text-slate-100 placeholder-slate-400 focus:outline-none"
          />
          <kbd className="rounded border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-1.5 py-0.5 text-[10px] font-mono text-slate-400">
            ESC
          </kbd>
        </div>

        <div className="max-h-[55vh] overflow-y-auto p-2 space-y-2">
          {grouped.length === 0 ? (
            <div className="py-10 text-center text-xs text-slate-400">未找到匹配的页面或操作</div>
          ) : (
            grouped.map(({ group, entries }) => (
              <div key={group} className="space-y-0.5">
                <div className="px-2.5 py-1 text-[10px] font-semibold text-slate-400 uppercase tracking-wider">
                  {group}
                </div>
                {entries.map(({ item, index }) => (
                  <button
                    key={item.id}
                    type="button"
                    onMouseEnter={() => setSelectedIndex(index)}
                    onClick={() => executeItem(item)}
                    className={`w-full flex items-center gap-3 px-2.5 py-2 rounded-xl text-left transition-colors cursor-pointer ${
                      index === selectedIndex
                        ? 'bg-blue-50 dark:bg-blue-950/60 text-blue-700 dark:text-blue-300'
                        : 'text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-800/70'
                    }`}
                  >
                    <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-slate-100/80 dark:bg-slate-800 shrink-0">
                      {item.icon}
                    </span>
                    <div className="flex-1 min-w-0">
                      <div className="text-xs font-semibold truncate">{item.label}</div>
                      {item.hint && (
                        <div className="text-[11px] text-slate-400 dark:text-slate-500 truncate">{item.hint}</div>
                      )}
                    </div>
                  </button>
                ))}
              </div>
            ))
          )}
        </div>

        <div className="px-4 py-2 border-t border-slate-100 dark:border-slate-800 flex items-center justify-between text-[10px] text-slate-400">
          <span>↑↓ 选择 · Enter 确认</span>
          <span className="font-mono">⌘K / Ctrl+K</span>
        </div>
      </div>
    </div>
  )
}
