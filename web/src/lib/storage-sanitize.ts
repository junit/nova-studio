const SENSITIVE_HISTORY_KEY_RE =
  /(?:^|[_-])(token|secret|password|passwd|apikey|api_key|access_key|secret_key|private_key|signature|usersig|authorization|cookie|credential|client_secret)(?:$|[_-])/i

/**
 * Recursively redact credential-like keys and Authorization header values before
 * writing invoke history payloads/responses to browser localStorage.
 */
export function sanitizeInvokeResponseForStorage(value: unknown, depth = 0): unknown {
  if (depth > 8 || value === null || value === undefined) return value
  if (typeof value === 'string') {
    if (/^(Bearer|Basic)\s+\S+/i.test(value)) return '[redacted]'
    return value
  }
  if (typeof value !== 'object') return value
  if (Array.isArray(value)) {
    return value.slice(0, 100).map((item) => sanitizeInvokeResponseForStorage(item, depth + 1))
  }
  const out: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
    if (SENSITIVE_HISTORY_KEY_RE.test(k)) {
      out[k] = '[redacted]'
    } else {
      out[k] = sanitizeInvokeResponseForStorage(v, depth + 1)
    }
  }
  return out
}
