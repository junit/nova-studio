import { RefreshCw, ShieldAlert, ShieldCheck } from 'lucide-react'
import {
  categoryLabel,
  severityPresentation,
  verdictPresentation,
  type ScriptSkillDraft,
  type SkillScanFinding,
  type SkillSecurityScanReport,
} from '@/lib/skill-security-ui'

export type { ScriptSkillDraft, SkillScanFinding, SkillSecurityScanReport }

interface SkillSecurityReportViewProps {
  report?: SkillSecurityScanReport | null
  astError?: string | null
  loading?: boolean
  error?: string
  onRescan?: () => void
  rescanning?: boolean
}

export function SkillSecurityReportView({
  report,
  astError,
  loading = false,
  error = '',
  onRescan,
  rescanning = false,
}: SkillSecurityReportViewProps) {
  if (loading && !report) {
    return (
      <div className="rounded-lg border border-slate-200 dark:border-slate-800 px-3 py-2.5 text-xs text-slate-500 flex items-center gap-2">
        <RefreshCw className="h-3.5 w-3.5 animate-spin text-blue-500 shrink-0" />
        <span>正在执行静态安全扫描…</span>
      </div>
    )
  }

  if (error && !report) {
    return (
      <div className="rounded-lg border border-red-200 dark:border-red-900/70 bg-red-50/40 dark:bg-red-950/20 px-3 py-2.5 text-xs text-red-700 dark:text-red-300 flex items-center justify-between gap-3">
        <span>安全扫描失败：{error}</span>
        {onRescan && (
          <button
            type="button"
            onClick={onRescan}
            className="text-xs font-medium text-blue-600 dark:text-blue-400 hover:underline shrink-0 cursor-pointer"
          >
            重试扫描
          </button>
        )}
      </div>
    )
  }

  if (!report && !astError) return null

  const meta = verdictPresentation(report?.verdict)
  const findings = report?.findings || []

  return (
    <div className={`rounded-lg border px-3 py-2.5 text-xs space-y-2 ${meta.borderClass}`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          {report?.verdict === 'safe' ? (
            <ShieldCheck className="h-4 w-4 text-emerald-600 dark:text-emerald-400 shrink-0" />
          ) : (
            <ShieldAlert className={`h-4 w-4 shrink-0 ${report?.verdict === 'caution' ? 'text-amber-600 dark:text-amber-400' : 'text-red-600 dark:text-red-400'}`} />
          )}
          <span className={`inline-flex items-center px-2 py-0.5 rounded-md border font-medium text-[11px] ${meta.badgeClass}`}>
            {meta.label}
          </span>
          {report?.scanner_version && (
            <span className="font-mono text-[10px] text-slate-400 dark:text-slate-500">
              {report.scanner_version}
            </span>
          )}
        </div>

        {onRescan && (
          <button
            type="button"
            onClick={onRescan}
            disabled={rescanning || loading}
            className="inline-flex items-center gap-1 text-[11px] font-medium text-blue-600 dark:text-blue-400 hover:underline disabled:opacity-50 cursor-pointer shrink-0"
          >
            <RefreshCw className={`h-3 w-3 ${(rescanning || loading) ? 'animate-spin' : ''}`} />
            <span>{rescanning || loading ? '扫描中…' : '重新扫描'}</span>
          </button>
        )}
      </div>

      {report?.summary && (
        <p className="text-slate-700 dark:text-slate-300 leading-relaxed">{report.summary}</p>
      )}

      {astError && (
        <div className="rounded-md border border-red-200 dark:border-red-900 bg-red-50/70 dark:bg-red-950/40 px-2.5 py-1.5 text-red-700 dark:text-red-300">
          <span className="font-medium">AST 预检未通过：</span>
          <span>{astError}</span>
        </div>
      )}

      {findings.length > 0 && (
        <div className="divide-y divide-slate-200/80 dark:divide-slate-800 border-t border-slate-200/80 dark:border-slate-800 pt-1">
          {findings.map((finding, idx) => {
            const sev = severityPresentation(finding.severity)
            return (
              <div key={`${finding.pattern_id}-${finding.line}-${idx}`} className="py-1.5 space-y-1">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="px-1.5 py-0.5 rounded bg-slate-200/70 dark:bg-slate-800 font-mono text-[10px] text-slate-700 dark:text-slate-300 tabular-nums">
                    第 {finding.line} 行
                  </span>
                  <span className={`px-1.5 py-0.5 rounded font-medium text-[10px] ${sev.className}`}>
                    {sev.label}
                  </span>
                  <span className="text-[11px] font-medium text-slate-600 dark:text-slate-400">
                    {categoryLabel(finding.category)}
                  </span>
                  {finding.match && (
                    <code className="px-1.5 py-0.5 rounded bg-white/80 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 font-mono text-[10px] text-slate-800 dark:text-slate-200 break-all">
                      {finding.match}
                    </code>
                  )}
                </div>
                <p className="text-[11px] text-slate-600 dark:text-slate-300 leading-relaxed">
                  {finding.description}
                </p>
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
