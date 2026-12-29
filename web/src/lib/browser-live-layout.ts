export type BrowserOpenMode = 'pip' | 'expanded'
export type BrowserViewMode = 'minimized' | BrowserOpenMode
export type BrowserBackendPreference = 'auto' | 'local' | 'sandbox'
export type EffectiveBrowserBackend = 'local' | 'sandbox' | 'none'

export const BROWSER_DESKTOP_WIDTH = 1280
export const BROWSER_DESKTOP_HEIGHT = 800
export const BROWSER_DESKTOP_ASPECT = BROWSER_DESKTOP_WIDTH / BROWSER_DESKTOP_HEIGHT

export const DEFAULT_PIP_WIDTH = 380
export const MIN_PIP_WIDTH = 300
export const DEFAULT_EXPANDED_MAX_WIDTH = 1280
export const MIN_EXPANDED_WIDTH = 520

export function resolveNextBrowserViewMode(
  current: BrowserViewMode,
  lastOpenMode: BrowserOpenMode,
): BrowserViewMode {
  if (current !== 'minimized') {
    return 'minimized'
  }
  return lastOpenMode === 'expanded' ? 'expanded' : 'pip'
}

export function resolveFrontendBrowserBackend(opts: {
  requested?: BrowserBackendPreference
  preferred?: BrowserBackendPreference
  localConnected: boolean
  sandboxEnabled: boolean
}): EffectiveBrowserBackend {
  const requested = opts.requested || 'auto'
  const preferred = opts.preferred || 'auto'
  if (requested === 'sandbox') {
    return opts.sandboxEnabled ? 'sandbox' : 'none'
  }
  if (requested === 'local') {
    return opts.localConnected ? 'local' : 'none'
  }
  if (preferred === 'sandbox') {
    if (opts.sandboxEnabled) return 'sandbox'
    return opts.localConnected ? 'local' : 'none'
  }
  if (opts.localConnected) return 'local'
  return opts.sandboxEnabled ? 'sandbox' : 'none'
}

const LOCAL_ACTION_LABELS: Record<string, string> = {
  open: '打开网页',
  snapshot: '读取页面',
  click: '点击交互',
  hover: '悬停元素',
  type: '填写表单',
  select: '选择下拉项',
  press: '按键操作',
  scroll: '滚动页面',
  navigate_history: '页面导航',
  tab_list: '查看标签页',
  tab_create: '新建标签页',
  tab_select: '切换标签页',
  tab_close: '关闭标签页',
  tab_borrow: '借用标签页',
  tab_return: '归还标签页',
  screenshot: '截取画面',
  focus: '聚焦窗口',
  console_logs: '读取控制台',
  network_logs: '读取网络日志',
}

export function formatLocalBrowserActionLabel(action: string): string {
  const clean = String(action || '').trim().toLowerCase()
  return LOCAL_ACTION_LABELS[clean] || ''
}

export function extractDisplayHost(rawUrl: string): string {
  const trimmed = String(rawUrl || '').trim()
  if (!trimmed) return ''
  try {
    const parsed = new URL(trimmed)
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      return ''
    }
    return parsed.hostname
  } catch {
    return ''
  }
}

export function computeBrowserMaxWidth(
  viewportWidth: number,
  viewportHeight: number,
  chromeHeight: number,
  margin = 32,
): number {
  const safeW = Number.isFinite(viewportWidth) ? viewportWidth : 1280
  const safeH = Number.isFinite(viewportHeight) ? viewportHeight : 800
  const safeChrome = Number.isFinite(chromeHeight) ? Math.max(0, chromeHeight) : 46
  const maxByWidth = Math.max(240, Math.floor(safeW - margin))
  const maxViewportHeight = Math.max(150, Math.floor(safeH - margin - safeChrome))
  const maxByHeight = Math.floor(maxViewportHeight * BROWSER_DESKTOP_ASPECT)
  return Math.max(240, Math.min(maxByWidth, maxByHeight))
}

export function computeBrowserExpandedWidth(
  viewportWidth: number,
  viewportHeight: number,
  chromeHeight: number,
  preferredWidth?: number | null,
): number {
  const margin = viewportWidth < 640 ? 16 : 32
  const maxW = computeBrowserMaxWidth(viewportWidth, viewportHeight, chromeHeight, margin)
  const target =
    typeof preferredWidth === 'number' && Number.isFinite(preferredWidth) && preferredWidth > 0
      ? Math.max(Math.min(MIN_EXPANDED_WIDTH, maxW), Math.round(preferredWidth))
      : Math.min(DEFAULT_EXPANDED_MAX_WIDTH, maxW)
  return Math.min(target, maxW)
}

export function computeBrowserPipWidth(
  viewportWidth: number,
  viewportHeight: number,
  chromeHeight: number,
): number {
  const margin = viewportWidth < 640 ? 16 : 32
  const maxW = computeBrowserMaxWidth(viewportWidth, viewportHeight, chromeHeight, margin)
  return Math.min(DEFAULT_PIP_WIDTH, maxW)
}

export function computeBrowserResizedWidth(
  baseWidth: number,
  dx: number,
  dy: number,
  viewportWidth: number,
  viewportHeight: number,
  chromeHeight: number,
): number {
  const margin = viewportWidth < 640 ? 16 : 32
  const maxW = computeBrowserMaxWidth(viewportWidth, viewportHeight, chromeHeight, margin)
  const minW = Math.min(MIN_EXPANDED_WIDTH, maxW)
  const projected =
    Math.abs(dx) >= Math.abs(dy * BROWSER_DESKTOP_ASPECT)
      ? baseWidth + dx
      : baseWidth + dy * BROWSER_DESKTOP_ASPECT
  return Math.max(minW, Math.min(maxW, Math.round(projected)))
}
