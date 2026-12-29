export type BrowserOpenMode = 'pip' | 'expanded'
export type BrowserViewMode = 'minimized' | BrowserOpenMode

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
