/**
 * Shared URL validation and POSIX shell single-quote escaping helpers.
 */

export function safeHttpUrl(raw: string | null | undefined): string | null {
  if (!raw || typeof raw !== 'string') return null
  const trimmed = raw.trim()
  if (!trimmed) return null
  try {
    const parsed = new URL(trimmed)
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.toString()
    }
    return null
  } catch {
    return null
  }
}

export function quoteShellSingle(value: string): string {
  return `'${String(value ?? '').replace(/'/g, `'\\''`)}'`
}

/**
 * Escape a value placed inside an existing single-quoted POSIX shell literal.
 */
export function escapeSingleQuotedShellArg(value: string): string {
  return String(value ?? '').replace(/'/g, `'\\''`)
}
