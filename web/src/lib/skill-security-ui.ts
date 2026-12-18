export type SkillScanVerdict = 'safe' | 'caution' | 'dangerous'

export interface SkillScanFinding {
  pattern_id: string
  severity: 'critical' | 'high' | 'medium' | 'low' | string
  category: string
  line: number
  match: string
  description: string
}

export interface SkillSecurityScanReport {
  verdict: SkillScanVerdict | string
  scanner_version: string
  summary: string
  findings: SkillScanFinding[]
}

export interface ScriptSkillDraft {
  name: string
  description: string
  python_code: string
  input_schema: Record<string, string>
  schema_format: 'description-map' | 'json-schema-2020-12'
}

export interface VerdictPresentation {
  label: string
  badgeClass: string
  borderClass: string
  tone: 'emerald' | 'amber' | 'red' | 'slate'
}

const VERDICT_MAP: Record<string, VerdictPresentation> = {
  safe: {
    label: '安全通过 (safe)',
    badgeClass: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/50 dark:text-emerald-300 dark:border-emerald-800',
    borderClass: 'border-emerald-200 bg-emerald-50/40 dark:border-emerald-900/70 dark:bg-emerald-950/20',
    tone: 'emerald',
  },
  caution: {
    label: '高危需复核 (pending_review)',
    badgeClass: 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/50 dark:text-amber-300 dark:border-amber-800',
    borderClass: 'border-amber-200 bg-amber-50/40 dark:border-amber-900/70 dark:bg-amber-950/20',
    tone: 'amber',
  },
  dangerous: {
    label: '高危拦截 (dangerous)',
    badgeClass: 'bg-red-50 text-red-700 border-red-200 dark:bg-red-950/50 dark:text-red-300 dark:border-red-800',
    borderClass: 'border-red-200 bg-red-50/40 dark:border-red-900/70 dark:bg-red-950/20',
    tone: 'red',
  },
}

export function verdictPresentation(verdict: string | undefined | null): VerdictPresentation {
  const key = String(verdict || '').trim().toLowerCase()
  return VERDICT_MAP[key] || {
    label: key || '未知结论',
    badgeClass: 'bg-slate-100 text-slate-700 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700',
    borderClass: 'border-slate-200 bg-slate-50/60 dark:border-slate-800 dark:bg-slate-900/60',
    tone: 'slate',
  }
}

const CATEGORY_LABELS: Record<string, string> = {
  credentials: '凭据泄露',
  escape: '沙箱逃逸',
  obfuscation: '代码混淆',
  exfiltration: '外传风险',
  prompt_injection: '提示词注入',
  destructive: '高危云操作',
  syntax: '语法错误',
}

export function categoryLabel(category: string | undefined | null): string {
  const key = String(category || '').trim().toLowerCase()
  return CATEGORY_LABELS[key] || category || '其他'
}

const SEVERITY_LABELS: Record<string, { label: string; className: string }> = {
  critical: {
    label: '严重',
    className: 'bg-red-100 text-red-700 dark:bg-red-950/70 dark:text-red-300',
  },
  high: {
    label: '高危',
    className: 'bg-red-50 text-red-600 dark:bg-red-950/50 dark:text-red-300',
  },
  medium: {
    label: '中危',
    className: 'bg-amber-100 text-amber-700 dark:bg-amber-950/60 dark:text-amber-300',
  },
  low: {
    label: '提示',
    className: 'bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300',
  },
}

export function severityPresentation(severity: string | undefined | null): { label: string; className: string } {
  const key = String(severity || '').trim().toLowerCase()
  return SEVERITY_LABELS[key] || {
    label: key || '未知',
    className: 'bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300',
  }
}

export interface HighlightPart {
  text: string
  highlighted: boolean
}

/**
 * Safely split a snippet into plain & matched parts for highlighting without HTML injection.
 */
export function highlightSnippetParts(snippet: string, query: string): HighlightPart[] {
  const text = String(snippet || '')
  const rawQuery = String(query || '').trim()
  if (!text || !rawQuery) return text ? [{ text, highlighted: false }] : []

  const terms = Array.from(
    new Set(
      rawQuery
        .split(/[\s,，、/]+/)
        .map((t) => t.trim())
        .filter((t) => t.length >= 2),
    ),
  )
    .sort((a, b) => b.length - a.length)
    .slice(0, 6)

  if (terms.length === 0) {
    terms.push(rawQuery)
  }

  const escaped = terms.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')
  const regex = new RegExp(`(${escaped})`, 'gi')
  const parts: HighlightPart[] = []
  let lastIndex = 0

  for (const match of text.matchAll(regex)) {
    const idx = match.index ?? -1
    if (idx < 0) continue
    if (idx > lastIndex) {
      parts.push({ text: text.slice(lastIndex, idx), highlighted: false })
    }
    const matched = match[0]
    if (matched) {
      parts.push({ text: matched, highlighted: true })
    }
    lastIndex = idx + matched.length
  }

  if (lastIndex < text.length) {
    parts.push({ text: text.slice(lastIndex), highlighted: false })
  }

  return parts.length > 0 ? parts : [{ text, highlighted: false }]
}
