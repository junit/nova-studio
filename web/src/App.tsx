import React, { lazy, useState, useEffect, useCallback } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import {
  CheckCircle2,
  AlertCircle,
  AlertTriangle,
  Info,
  X,
  Terminal,
  BookOpen,
  Layers,
  Settings,
  Bot,
  Database,
  Loader2,
} from 'lucide-react'
import { Header } from '@/components/common/Header'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { GlobalCommandPalette } from '@/components/common/GlobalCommandPalette'
import { LazyBoundary, PanelErrorBoundary } from '@/components/common/LazyBoundary'
import { useApiStore } from '@/stores/apiStore'
import { useThemeStore } from '@/stores/themeStore'
import { readAppStorage, writeAppStorage } from '@/lib/storage'

export type MainNavTab = 'sandbox' | 'docs' | 'batch' | 'agent' | 'knowledge' | 'settings'

const VALID_TABS: MainNavTab[] = ['sandbox', 'docs', 'batch', 'agent', 'knowledge', 'settings']
const NAV_STORAGE_KEY = 'active_main_nav_tab'

function createLazyLoader<P = {}>(
  factory: () => Promise<{ default: React.ComponentType<P> }>
) {
  let pending: Promise<{ default: React.ComponentType<P> }> | null = null
  const load = () => {
    if (!pending) {
      pending = factory().catch((error) => {
        pending = null
        throw error
      })
    }
    return pending
  }
  return {
    Component: lazy(load),
    preload: () => {
      void load()
    },
  }
}

const apiTreeLoader = createLazyLoader(() =>
  import('@/components/panels/ApiTreePanel').then(({ ApiTreePanel }) => ({ default: ApiTreePanel }))
)
const apiWorkbenchLoader = createLazyLoader(() =>
  import('@/components/panels/ApiWorkbenchPanel').then(({ ApiWorkbenchPanel }) => ({ default: ApiWorkbenchPanel }))
)
const docsCenterLoader = createLazyLoader(() =>
  import('@/components/panels/DocsCenterPanel').then(({ DocsCenterPanel }) => ({ default: DocsCenterPanel }))
)
const batchCenterLoader = createLazyLoader(() =>
  import('@/components/panels/BatchCenter').then(({ BatchCenter }) => ({ default: BatchCenter }))
)
const agentPanelLoader = createLazyLoader(() =>
  import('@/components/panels/AgentPanel').then(({ AgentPanel }) => ({ default: AgentPanel }))
)
const settingsPanelLoader = createLazyLoader(() =>
  import('@/components/panels/SettingsPanel').then(({ SettingsPanel }) => ({ default: SettingsPanel }))
)
const knowledgeCenterLoader = createLazyLoader(() =>
  import('@/components/panels/KnowledgeCenterPanel').then(({ KnowledgeCenterPanel }) => ({ default: KnowledgeCenterPanel }))
)

const ApiTreePanel = apiTreeLoader.Component
const ApiWorkbenchPanel = apiWorkbenchLoader.Component
const DocsCenterPanel = docsCenterLoader.Component
const BatchCenter = batchCenterLoader.Component
const AgentPanel = agentPanelLoader.Component
const KnowledgeCenterPanel = knowledgeCenterLoader.Component
const SettingsPanel = settingsPanelLoader.Component

const preloadTab = (tab: MainNavTab) => {
  if (tab === 'sandbox') {
    apiTreeLoader.preload()
    apiWorkbenchLoader.preload()
  } else if (tab === 'docs') {
    docsCenterLoader.preload()
  } else if (tab === 'batch') {
    batchCenterLoader.preload()
  } else if (tab === 'agent') {
    agentPanelLoader.preload()
  } else if (tab === 'knowledge') {
    knowledgeCenterLoader.preload()
  } else if (tab === 'settings') {
    settingsPanelLoader.preload()
  }
}

function PanelFallback({ label = '页面加载中…' }: { label?: string }) {
  return (
    <div className="flex h-full min-h-32 flex-col items-center justify-center gap-2.5 text-xs font-medium text-slate-500 dark:text-slate-400">
      <Loader2 className="h-5 w-5 text-blue-500 animate-spin" />
      <span>{label}</span>
    </div>
  )
}

function AgentPanelFallback() {
  return (
    <div className="flex h-full w-full overflow-hidden bg-slate-50 dark:bg-slate-950 relative">
      <aside className="hidden lg:flex w-64 lg:w-72 h-full border-r border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 flex-col shrink-0">
        <div className="h-14 shrink-0 px-3.5 border-b border-slate-200 dark:border-slate-800 flex items-center justify-between">
          <div className="h-4 w-24 rounded-md bg-slate-200/70 dark:bg-slate-800 animate-pulse" />
          <div className="h-6 w-12 rounded-lg bg-slate-200/70 dark:bg-slate-800 animate-pulse" />
        </div>
        <div className="p-2 space-y-2 flex-1">
          {[0, 1, 2].map((item) => (
            <div
              key={item}
              className="flex items-center gap-3 p-2.5 rounded-xl bg-slate-100/70 dark:bg-slate-800/40 animate-pulse"
            >
              <div className="w-11 h-11 rounded-2xl bg-slate-200/80 dark:bg-slate-700/60 shrink-0" />
              <div className="flex-1 space-y-2">
                <div className="h-3 w-24 rounded bg-slate-200/80 dark:bg-slate-700/60" />
                <div className="h-2.5 w-32 rounded bg-slate-200/60 dark:bg-slate-800" />
              </div>
            </div>
          ))}
        </div>
      </aside>
      <section className="flex-1 min-w-0 flex flex-col h-full overflow-hidden bg-slate-50 dark:bg-slate-950">
        <div className="h-14 border-b border-slate-200 dark:border-slate-800 bg-white/80 dark:bg-slate-900/80 px-3 sm:px-4 flex items-center shrink-0">
          <div className="h-4 w-36 rounded-md bg-slate-200/70 dark:bg-slate-800 animate-pulse" />
        </div>
        <div className="flex-1 flex flex-col items-center justify-center text-center p-6">
          <Loader2 className="h-7 w-7 text-blue-500 animate-spin mb-3" />
          <p className="text-xs font-medium text-slate-500 dark:text-slate-400">正在加载智能助手...</p>
        </div>
      </section>
    </div>
  )
}

function getInitialNavTab(): MainNavTab {
  if (typeof window === 'undefined') return 'sandbox'

  // 1. 优先读取 URL hash (如 #docs, #batch, #agent, #settings, #sandbox)
  const hash = window.location.hash.replace(/^#/, '').toLowerCase()
  if (hash === 'extensions') {
    useApiStore.getState().setSettingsTarget({ section: 'extensions' })
    return 'settings'
  }
  if (VALID_TABS.includes(hash as MainNavTab)) {
    return hash as MainNavTab
  }

  // 2. 读取持久化缓存
  try {
    const saved = readAppStorage(localStorage, NAV_STORAGE_KEY)
    if (saved === 'extensions') {
      useApiStore.getState().setSettingsTarget({ section: 'extensions' })
      return 'settings'
    }
    if (saved && VALID_TABS.includes(saved as MainNavTab)) {
      return saved as MainNavTab
    }
  } catch (e) {
    console.warn('Failed to read nav tab from localStorage', e)
  }

  return 'sandbox'
}

export function App() {
  const [activeTab, setActiveTab] = useState<MainNavTab>(getInitialNavTab)
  const [pendingNavTab, setPendingNavTab] = useState<MainNavTab | null>(null)
  const [isMobile, setIsMobile] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.innerWidth < 1024 : false
  )
  const [isDraggingSidebar, setIsDraggingSidebar] = useState<boolean>(false)

  const {
    fetchApis,
    isSidebarOpen,
    toggleSidebar,
    sidebarWidth,
    setSidebarWidth,
    settingsDirty,
    setSettingsDirty,
    toast,
    showToast,
    dismissToast,
  } = useApiStore()
  const { isDark, toggleTheme } = useThemeStore()

  const requestSelectTab = useCallback(
    (next: MainNavTab) => {
      if (next === activeTab) return
      if (activeTab === 'settings' && next !== 'settings' && settingsDirty) {
        setPendingNavTab(next)
        return
      }
      setActiveTab(next)
    },
    [activeTab, settingsDirty],
  )

  // 监听窗口尺寸变化，自适应移动端与桌面端
  useEffect(() => {
    const handleResize = () => {
      setIsMobile(window.innerWidth < 1024)
    }
    handleResize()
    window.addEventListener('resize', handleResize)
    return () => window.removeEventListener('resize', handleResize)
  }, [])

  // 快捷键 Cmd+B / Ctrl+B 切换侧边栏收缩与展开（仅在接口调试页且不在输入框/编辑器中生效，避免拦截 Markdown 加粗）
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'b') {
        if (activeTab !== 'sandbox') return
        const el = e.target as HTMLElement | null
        if (
          el &&
          (el.tagName === 'INPUT' ||
            el.tagName === 'TEXTAREA' ||
            el.tagName === 'SELECT' ||
            el.isContentEditable ||
            Boolean(el.closest('.cm-editor')))
        ) {
          return
        }
        e.preventDefault()
        toggleSidebar()
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [activeTab, toggleSidebar])

  // 持久化当前激活的顶部主导航 Tab 并静默同步 URL hash
  useEffect(() => {
    try {
      writeAppStorage(localStorage, NAV_STORAGE_KEY, activeTab)
      if (typeof window !== 'undefined' && window.location.hash.replace(/^#/, '') !== activeTab) {
        window.history.replaceState(null, '', `#${activeTab}`)
      }
    } catch (e) {
      console.warn('Failed to persist nav tab to localStorage', e)
    }
  }, [activeTab])

  // 监听浏览器 URL hash 变动（如前进/后退或外部跳转）
  useEffect(() => {
    const handleHashChange = () => {
      const hash = window.location.hash.replace(/^#/, '').toLowerCase()
      if (hash === 'extensions') {
        useApiStore.getState().setSettingsTarget({ section: 'extensions' })
        setActiveTab('settings')
        return
      }
      if (hash === 'network-settings') {
        useApiStore.getState().setSettingsTarget({ section: 'network', openDeployment: true })
        setActiveTab('settings')
        return
      }
      if (VALID_TABS.includes(hash as MainNavTab)) {
        setActiveTab(hash as MainNavTab)
      }
    }
    window.addEventListener('hashchange', handleHashChange)
    return () => window.removeEventListener('hashchange', handleHashChange)
  }, [])

  useEffect(() => {
    fetchApis()
  }, [fetchApis])

  // 空闲时预加载其余主面板代码分块，减少首次切换页签时的加载闪屏
  useEffect(() => {
    if (typeof window === 'undefined') return
    const runPrefetch = () => {
      for (const tab of VALID_TABS) {
        if (tab !== activeTab) preloadTab(tab)
      }
    }
    const idleWindow = window as Window & {
      requestIdleCallback?: (callback: () => void, options?: { timeout: number }) => number
      cancelIdleCallback?: (handle: number) => void
    }
    if (typeof idleWindow.requestIdleCallback === 'function') {
      const handle = idleWindow.requestIdleCallback(runPrefetch, { timeout: 1500 })
      return () => idleWindow.cancelIdleCallback?.(handle)
    }
    const timer = window.setTimeout(runPrefetch, 1000)
    return () => window.clearTimeout(timer)
  }, [activeTab])

  // 处理 MCP OAuth 浏览器回调重定向状态
  useEffect(() => {
    if (typeof window === 'undefined') return
    const params = new URLSearchParams(window.location.search)
    const status = params.get('extension_oauth')
    if (!status) return
    const isOAuthPopup = Boolean(window.opener) && window.name === 'nova_mcp_oauth'
    if (isOAuthPopup) {
      if (status === 'success') {
        showToast({ type: 'success', message: 'MCP OAuth 授权已完成，正在自动关闭窗口…' }, 4000)
      } else {
        showToast({ type: 'error', message: 'MCP OAuth 授权未完成或已过期，正在关闭窗口…' }, 4000)
      }
      params.delete('extension_oauth')
      const query = params.toString()
      const cleanUrl = `${window.location.pathname}${query ? `?${query}` : ''}`
      window.history.replaceState(null, '', cleanUrl)
      const timer = window.setTimeout(() => {
        try { window.close() } catch { /* ignore */ }
      }, 300)
      return () => window.clearTimeout(timer)
    }
    useApiStore.getState().setSettingsTarget({ section: 'extensions' })
    setActiveTab('settings')
    if (status === 'success') {
      showToast({
        type: 'success',
        message: 'MCP OAuth 授权已完成，请在「系统配置 → MCP 与技能」中点击对应服务同步工具目录。',
      }, 8000)
    } else if (status === 'unavailable') {
      showToast({
        type: 'error',
        message: '扩展主密钥尚未配置，无法完成 MCP OAuth 授权。',
      }, 8000)
    } else {
      showToast({
        type: 'error',
        message: 'MCP OAuth 授权未完成或已过期，请在「系统配置 → MCP 与技能」中重试。',
      }, 8000)
    }
    params.delete('extension_oauth')
    const query = params.toString()
    const cleanUrl = `${window.location.pathname}${query ? `?${query}` : ''}${window.location.hash || '#settings'}`
    window.history.replaceState(null, '', cleanUrl)
  }, [showToast])

  // 鼠标拖拽微调侧栏宽度（拖拽期间禁用宽度补间避免发粘；锁定文本选中；双击复位 320px）
  const handleMouseDown = (e: React.MouseEvent) => {
    e.preventDefault()
    const startX = e.clientX
    const startWidth = sidebarWidth
    const prevUserSelect = document.body.style.userSelect
    const prevCursor = document.body.style.cursor
    document.body.style.userSelect = 'none'
    document.body.style.cursor = 'col-resize'
    setIsDraggingSidebar(true)

    const onMouseMove = (moveEvent: MouseEvent) => {
      const delta = moveEvent.clientX - startX
      setSidebarWidth(startWidth + delta)
    }

    const onMouseUp = () => {
      document.body.style.userSelect = prevUserSelect
      document.body.style.cursor = prevCursor
      setIsDraggingSidebar(false)
      window.removeEventListener('mousemove', onMouseMove)
      window.removeEventListener('mouseup', onMouseUp)
    }

    window.addEventListener('mousemove', onMouseMove)
    window.addEventListener('mouseup', onMouseUp)
  }

  const handleDoubleClickSplitter = () => {
    setSidebarWidth(320)
  }

  return (
    <div className="flex h-screen w-screen flex-col overflow-hidden bg-slate-50 dark:bg-slate-950 font-sans text-slate-900 dark:text-slate-100">
      {/* 顶部 Header（纯净无多余收缩按钮） */}
      <Header activeTab={activeTab} setActiveTab={requestSelectTab} onPrefetchTab={preloadTab} />

      {/* 主界面容器 */}
      <main className="flex-1 overflow-hidden relative pb-14 lg:pb-0">
        {activeTab === 'sandbox' && (
          <div className="flex h-full w-full overflow-hidden relative">
            {/* 移动端抽屉遮罩 (Backdrop) */}
            {isMobile && isSidebarOpen && (
              <div
                onClick={toggleSidebar}
                className="fixed inset-0 bg-slate-900/60 backdrop-blur-xs z-40 lg:hidden animate-in fade-in-50 duration-200"
              />
            )}

            {/* 树型导航栏：大屏无拖拽延迟动画，移动端为浮层抽屉 */}
            <aside
              style={{
                width: isMobile
                  ? isSidebarOpen
                    ? Math.min(340, typeof window !== 'undefined' ? window.innerWidth * 0.85 : 320)
                    : 0
                  : isSidebarOpen
                  ? sidebarWidth
                  : 0,
              }}
              className={`h-full shrink-0 overflow-hidden bg-white dark:bg-slate-900 ${
                isDraggingSidebar ? 'transition-none' : 'transition-[width,opacity] duration-150 ease-out'
              } ${isSidebarOpen ? 'opacity-100' : 'opacity-0 pointer-events-none'} ${
                isMobile
                  ? 'fixed inset-y-0 left-0 z-50 shadow-2xl border-r border-slate-200 dark:border-slate-800'
                  : 'relative z-20'
              }`}
            >
              <div
                style={{
                  width: isMobile
                    ? Math.min(340, typeof window !== 'undefined' ? window.innerWidth * 0.85 : 320)
                    : sidebarWidth,
                }}
                className="h-full"
              >
                <PanelErrorBoundary>
                  <LazyBoundary fallback={<PanelFallback label="API 导航加载中…" />}>
                    <ApiTreePanel
                      isMobile={isMobile}
                      onNavigateToBatch={() => {
                        setActiveTab('batch')
                        if (isMobile && isSidebarOpen) toggleSidebar()
                      }}
                      onCloseSidebar={() => {
                        if (isSidebarOpen) toggleSidebar()
                      }}
                    />
                  </LazyBoundary>
                </PanelErrorBoundary>
              </div>
            </aside>

            {/* 大屏模式下的极简拖拽分隔线（双击复位 320px，收起按钮位于导航栏与 Tab 栏两端，零遮挡） */}
            {isSidebarOpen ? (
              <div
                onMouseDown={handleMouseDown}
                onDoubleClick={handleDoubleClickSplitter}
                title="左右拖拽调整宽度，双击复位 320px（⌘B 收起）"
                className="hidden lg:flex relative w-1 h-full cursor-col-resize items-center justify-center bg-slate-200/80 dark:bg-slate-800 hover:bg-blue-500/50 active:bg-blue-600 transition-colors z-30 shrink-0"
              />
            ) : (
              /* 移动端/小屏收起状态：悬浮于左下角的轻盈 Pill 胶囊按钮 */
              <button
                type="button"
                onClick={toggleSidebar}
                title="点击展开 API 导航抽屉"
                className="fixed bottom-18 left-3 z-30 flex lg:hidden items-center gap-1.5 py-1.5 px-3 rounded-full bg-blue-600 hover:bg-blue-500 text-white shadow-xl shadow-blue-600/30 active:scale-95 transition-all cursor-pointer"
              >
                <Layers className="h-3.5 w-3.5" />
                <span className="text-xs font-semibold">API 导航</span>
              </button>
            )}

            {/* 右侧互动调试沙箱工作台 */}
            <section className="flex-1 h-full min-w-0 overflow-hidden relative">
              <PanelErrorBoundary>
                <LazyBoundary fallback={<PanelFallback label="接口工作台加载中…" />}>
                  <ApiWorkbenchPanel
                    onSwitchToBatch={() => setActiveTab('batch')}
                    onNavigateToSettings={(serviceId) => {
                      useApiStore.getState().setSettingsTarget({
                        section: 'services',
                        ...(serviceId ? { serviceId } : {}),
                      })
                      requestSelectTab('settings')
                    }}
                  />
                </LazyBoundary>
              </PanelErrorBoundary>
            </section>
          </div>
        )}

        {activeTab === 'docs' && (
          <PanelErrorBoundary>
            <LazyBoundary fallback={<PanelFallback label="文档中心加载中…" />}>
              <DocsCenterPanel
                onNavigateToSandbox={() => requestSelectTab('sandbox')}
                onNavigateToSettings={() => {
                  useApiStore.getState().setSettingsTarget({ section: 'services' })
                  requestSelectTab('settings')
                }}
              />
            </LazyBoundary>
          </PanelErrorBoundary>
        )}

        {activeTab === 'batch' && (
          <PanelErrorBoundary>
            <LazyBoundary fallback={<PanelFallback label="批量调用加载中…" />}>
              <BatchCenter />
            </LazyBoundary>
          </PanelErrorBoundary>
        )}

        {activeTab === 'agent' && (
          <PanelErrorBoundary>
            <LazyBoundary fallback={<AgentPanelFallback />}>
              <AgentPanel
                onNavigateToSettings={() => setActiveTab('settings')}
                onNavigateToExtensions={(opts) => {
                  useApiStore.getState().setSettingsTarget({
                    section: 'extensions',
                    ...(opts?.tab ? { subTab: opts.tab } : {}),
                    ...(opts?.assetId ? { extensionAssetId: opts.assetId } : {}),
                  })
                  setActiveTab('settings')
                }}
              />
            </LazyBoundary>
          </PanelErrorBoundary>
        )}

        {activeTab === 'knowledge' && (
          <PanelErrorBoundary>
            <LazyBoundary fallback={<PanelFallback label="知识库加载中…" />}>
              <KnowledgeCenterPanel
                onOpenModelSettings={() => {
                  useApiStore.getState().setSettingsTarget({ section: 'model' })
                  requestSelectTab('settings')
                }}
              />
            </LazyBoundary>
          </PanelErrorBoundary>
        )}

        {activeTab === 'settings' && (
          <PanelErrorBoundary>
            <LazyBoundary fallback={<PanelFallback label="系统配置加载中…" />}>
              <SettingsPanel />
            </LazyBoundary>
          </PanelErrorBoundary>
        )}
      </main>

      {/* 移动端/平板专属：底部快捷原生 Tab 导航条 (LG 屏幕 1024px 以上自动隐藏) */}
      <nav className="flex lg:hidden fixed bottom-0 left-0 right-0 z-40 bg-white/95 dark:bg-slate-900/95 backdrop-blur-md border-t border-slate-200/80 dark:border-slate-800 items-center justify-around py-1.5 px-2 shadow-lg">
        <button
          type="button"
          onClick={() => requestSelectTab('sandbox')}
          onMouseEnter={() => preloadTab('sandbox')}
          onFocus={() => preloadTab('sandbox')}
          className={`flex flex-col items-center gap-0.5 py-1 px-2.5 rounded-lg text-[10px] font-semibold transition-colors cursor-pointer ${
            activeTab === 'sandbox'
              ? 'text-blue-600 dark:text-blue-400 font-bold'
              : 'text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
          }`}
        >
          <Terminal className="h-4 w-4" />
          <span>接口调试</span>
        </button>
        <button
          type="button"
          onClick={() => requestSelectTab('docs')}
          onMouseEnter={() => preloadTab('docs')}
          onFocus={() => preloadTab('docs')}
          className={`flex flex-col items-center gap-0.5 py-1 px-2.5 rounded-lg text-[10px] font-semibold transition-colors cursor-pointer ${
            activeTab === 'docs'
              ? 'text-blue-600 dark:text-blue-400 font-bold'
              : 'text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
          }`}
        >
          <BookOpen className="h-4 w-4" />
          <span>文档中心</span>
        </button>
        <button
          type="button"
          onClick={() => requestSelectTab('batch')}
          onMouseEnter={() => preloadTab('batch')}
          onFocus={() => preloadTab('batch')}
          className={`flex flex-col items-center gap-0.5 py-1 px-2.5 rounded-lg text-[10px] font-semibold transition-colors cursor-pointer ${
            activeTab === 'batch'
              ? 'text-blue-600 dark:text-blue-400 font-bold'
              : 'text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
          }`}
        >
          <Layers className="h-4 w-4" />
          <span>批量调用</span>
        </button>
        <button
          type="button"
          onClick={() => requestSelectTab('agent')}
          onMouseEnter={() => preloadTab('agent')}
          onFocus={() => preloadTab('agent')}
          className={`flex flex-col items-center gap-0.5 py-1 px-2.5 rounded-lg text-[10px] font-semibold transition-colors cursor-pointer ${
            activeTab === 'agent'
              ? 'text-blue-600 dark:text-blue-400 font-bold'
              : 'text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
          }`}
        >
          <Bot className="h-4 w-4" />
          <span>智能助手</span>
        </button>
        <button
          type="button"
          onClick={() => requestSelectTab('knowledge')}
          onMouseEnter={() => preloadTab('knowledge')}
          onFocus={() => preloadTab('knowledge')}
          className={`flex flex-col items-center gap-0.5 py-1 px-2 rounded-lg text-[10px] font-semibold transition-colors cursor-pointer ${
            activeTab === 'knowledge'
              ? 'text-blue-600 dark:text-blue-400 font-bold'
              : 'text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
          }`}
        >
          <Database className="h-4 w-4" />
          <span>知识库</span>
        </button>
        <button
          type="button"
          onClick={() => requestSelectTab('settings')}
          onMouseEnter={() => preloadTab('settings')}
          onFocus={() => preloadTab('settings')}
          className={`flex flex-col items-center gap-0.5 py-1 px-2.5 rounded-lg text-[10px] font-semibold transition-colors cursor-pointer ${
            activeTab === 'settings'
              ? 'text-blue-600 dark:text-blue-400 font-bold'
              : 'text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
          }`}
        >
          <Settings className="h-4 w-4" />
          <span>系统配置</span>
        </button>
      </nav>

      {/* 全局交互 Toast 提示 (带一键操作) */}
      <AnimatePresence>
        {toast && (
          <motion.div
            initial={{ opacity: 0, y: 30, scale: 0.9 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 20, scale: 0.9 }}
            transition={{ duration: 0.2 }}
            className="fixed bottom-16 md:bottom-6 right-3 md:right-6 z-50 flex items-center gap-3 px-4 py-3 rounded-2xl border border-slate-700/80 bg-slate-900/95 text-white shadow-2xl backdrop-blur-md"
          >
            {toast.type === 'error' ? (
              <AlertCircle className="h-4 w-4 text-rose-400 shrink-0" />
            ) : toast.type === 'warning' ? (
              <AlertTriangle className="h-4 w-4 text-amber-400 shrink-0" />
            ) : toast.type === 'info' ? (
              <Info className="h-4 w-4 text-sky-400 shrink-0" />
            ) : (
              <CheckCircle2 className="h-4 w-4 text-emerald-400 shrink-0" />
            )}
            <span className="text-xs font-medium text-slate-100">{toast.message}</span>
            {toast.actionLabel && (
              <button
                type="button"
                onClick={() => {
                  toast.onAction?.()
                  dismissToast()
                }}
                className="px-2.5 py-1 text-xs font-semibold rounded-lg bg-blue-600 hover:bg-blue-500 text-white transition-colors cursor-pointer shrink-0 ml-1"
              >
                {toast.actionLabel}
              </button>
            )}
            <button
              type="button"
              onClick={dismissToast}
              className="text-slate-400 hover:text-white p-1 ml-0.5 cursor-pointer rounded-lg hover:bg-slate-800"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </motion.div>
        )}
      </AnimatePresence>

      <GlobalCommandPalette
        activeTab={activeTab}
        onSelectTab={requestSelectTab}
        isDark={isDark}
        onToggleTheme={toggleTheme}
      />

      {pendingNavTab && (
        <ConfirmationDialog
          title="放弃系统配置中的未保存更改？"
          description="切换工作区将卸载当前配置页面，未保存的修改将会丢失。"
          confirmLabel="放弃并切换"
          destructive
          onCancel={() => setPendingNavTab(null)}
          onConfirm={() => {
            const next = pendingNavTab
            setPendingNavTab(null)
            setSettingsDirty(false)
            setActiveTab(next)
          }}
        />
      )}
    </div>
  )
}

export default App
