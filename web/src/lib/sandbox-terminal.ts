export interface TerminalDimensions {
  rows: number
  cols: number
}

export type TerminalControlFrame =
  | {
      type: 'ready'
      session_key?: string
      container_name?: string
      rows?: number
      cols?: number
      reattached?: boolean
      read_only?: boolean
      backend?: string
      gateway_id?: string
    }
  | {
      type: 'exit'
      code?: number | null
    }
  | {
      type: 'error'
      code?: string
      error?: string
    }
  | {
      type: 'pong'
    }

export interface TerminalThemePalette {
  background: string
  foreground: string
  cursor: string
  cursorAccent: string
  selectionBackground: string
  black: string
  red: string
  green: string
  yellow: string
  blue: string
  magenta: string
  cyan: string
  white: string
  brightBlack: string
  brightRed: string
  brightGreen: string
  brightYellow: string
  brightBlue: string
  brightMagenta: string
  brightCyan: string
  brightWhite: string
}

export const MIN_PTY_ROWS = 5
export const MAX_PTY_ROWS = 200
export const MIN_PTY_COLS = 20
export const MAX_PTY_COLS = 400

export function clampTerminalDimensions(rows: number, cols: number): TerminalDimensions {
  const safeRows = Number.isFinite(rows) ? Math.round(rows) : 24
  const safeCols = Number.isFinite(cols) ? Math.round(cols) : 80
  return {
    rows: Math.max(MIN_PTY_ROWS, Math.min(MAX_PTY_ROWS, safeRows)),
    cols: Math.max(MIN_PTY_COLS, Math.min(MAX_PTY_COLS, safeCols)),
  }
}

export function buildTerminalWsUrl(
  wsPath: string,
  ticket: string,
  dims: TerminalDimensions,
  locationLike?: { protocol?: string; host?: string },
): string {
  const loc =
    locationLike
    || (typeof window !== 'undefined' ? window.location : { protocol: 'http:', host: '127.0.0.1:8000' })
  const proto = String(loc.protocol || 'http:').toLowerCase() === 'https:' ? 'wss:' : 'ws:'
  const host = String(loc.host || '127.0.0.1:8000')
  const rawPath = String(wsPath || '').trim()
  const safePath = rawPath.startsWith('/') ? rawPath : `/${rawPath}`
  const clamped = clampTerminalDimensions(dims.rows, dims.cols)
  const params = new URLSearchParams({
    ticket: String(ticket || ''),
    rows: String(clamped.rows),
    cols: String(clamped.cols),
  })
  return `${proto}//${host}${safePath}?${params.toString()}`
}

export function parseTerminalControlFrame(rawText: string): TerminalControlFrame | null {
  if (!rawText) return null
  let parsed: unknown
  try {
    parsed = JSON.parse(rawText)
  } catch {
    return null
  }
  if (!parsed || typeof parsed !== 'object') return null
  const obj = parsed as Record<string, unknown>
  const type = String(obj.type || '').trim().toLowerCase()
  if (type === 'ready') {
    return {
      type: 'ready',
      session_key: typeof obj.session_key === 'string' ? obj.session_key : undefined,
      container_name: typeof obj.container_name === 'string' ? obj.container_name : undefined,
      rows: typeof obj.rows === 'number' ? obj.rows : undefined,
      cols: typeof obj.cols === 'number' ? obj.cols : undefined,
      reattached: typeof obj.reattached === 'boolean' ? obj.reattached : undefined,
      read_only: typeof obj.read_only === 'boolean' ? obj.read_only : undefined,
      backend: typeof obj.backend === 'string' ? obj.backend : undefined,
      gateway_id: typeof obj.gateway_id === 'string' ? obj.gateway_id : undefined,
    }
  }
  if (type === 'exit') {
    return {
      type: 'exit',
      code: typeof obj.code === 'number' ? obj.code : obj.code === null ? null : undefined,
    }
  }
  if (type === 'error') {
    return {
      type: 'error',
      code: typeof obj.code === 'string' ? obj.code : undefined,
      error: typeof obj.error === 'string' ? obj.error : '终端连接异常',
    }
  }
  if (type === 'pong') {
    return { type: 'pong' }
  }
  return null
}

export function formatTerminalResizeFrame(rows: number, cols: number): string {
  const clamped = clampTerminalDimensions(rows, cols)
  return JSON.stringify({ type: 'resize', rows: clamped.rows, cols: clamped.cols })
}

export function getTerminalTheme(isDark: boolean): TerminalThemePalette {
  if (isDark) {
    return {
      background: '#090d16',
      foreground: '#e2e8f0',
      cursor: '#34d399',
      cursorAccent: '#090d16',
      selectionBackground: '#334155',
      black: '#0f172a',
      red: '#f87171',
      green: '#34d399',
      yellow: '#fbbf24',
      blue: '#60a5fa',
      magenta: '#c084fc',
      cyan: '#22d3ee',
      white: '#e2e8f0',
      brightBlack: '#64748b',
      brightRed: '#fca5a5',
      brightGreen: '#6ee7b7',
      brightYellow: '#fde68a',
      brightBlue: '#93c5fd',
      brightMagenta: '#d8b4fe',
      brightCyan: '#67e8f9',
      brightWhite: '#f8fafc',
    }
  }
  return {
    background: '#f8fafc',
    foreground: '#0f172a',
    cursor: '#059669',
    cursorAccent: '#f8fafc',
    selectionBackground: '#cbd5e1',
    black: '#0f172a',
    red: '#dc2626',
    green: '#059669',
    yellow: '#d97706',
    blue: '#2563eb',
    magenta: '#9333ea',
    cyan: '#0891b2',
    white: '#e2e8f0',
    brightBlack: '#64748b',
    brightRed: '#ef4444',
    brightGreen: '#10b981',
    brightYellow: '#f59e0b',
    brightBlue: '#3b82f6',
    brightMagenta: '#a855f7',
    brightCyan: '#06b6d4',
    brightWhite: '#ffffff',
  }
}
