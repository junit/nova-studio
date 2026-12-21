import React from 'react'
import { CheckCircle2, Sparkles, XCircle } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { AssertionSummary, describeAssertionRule } from '@/lib/workbench-assertions'

export interface AssertionsResultViewProps {
  summary: AssertionSummary | null
  isDryRun: boolean
  totalConfigured: number
  onEditRules: () => void
}

export const AssertionsResultView: React.FC<AssertionsResultViewProps> = ({
  summary,
  isDryRun,
  totalConfigured,
  onEditRules,
}) => {
  if (isDryRun) {
    return (
      <div className="flex-1 min-h-0 flex items-center justify-center p-4">
        <div className="max-w-md rounded-xl border border-violet-200 dark:border-violet-800/70 bg-violet-50/80 dark:bg-violet-950/50 p-4 text-center space-y-2 font-sans">
          <Sparkles className="h-5 w-5 text-violet-600 dark:text-violet-400 mx-auto" />
          <p className="text-xs font-semibold text-violet-900 dark:text-violet-200">
            预览模式（Dry-Run）已跳过断言评估
          </p>
          <p className="text-[11px] text-violet-700 dark:text-violet-300 leading-relaxed">
            关闭右上角「预览模式」并发起真实请求后，系统会自动按已启用的 {totalConfigured} 条规则校验响应结果。
          </p>
        </div>
      </div>
    )
  }

  if (totalConfigured === 0 || !summary || summary.total === 0) {
    return (
      <div className="flex-1 min-h-0 flex items-center justify-center p-4">
        <div className="text-center space-y-2.5 font-sans">
          <p className="text-xs text-slate-500 dark:text-slate-400">
            {totalConfigured === 0 ? '当前接口尚未配置响应断言规则。' : '当前没有可评估的已启用断言规则或尚无真实响应。'}
          </p>
          <Button type="button" variant="outline" size="sm" onClick={onEditRules} className="h-7 text-xs cursor-pointer">
            去配置断言规则
          </Button>
        </div>
      </div>
    )
  }

  const allPassed = summary.failed === 0

  return (
    <div className="flex-1 min-h-0 overflow-auto space-y-2.5 font-sans">
      <div
        className={`flex items-center justify-between rounded-xl px-3.5 py-2 border text-xs font-semibold ${
          allPassed
            ? 'bg-emerald-50 border-emerald-200 text-emerald-800 dark:bg-emerald-950/40 dark:border-emerald-800/60 dark:text-emerald-300'
            : 'bg-rose-50 border-rose-200 text-rose-800 dark:bg-rose-950/40 dark:border-rose-800/60 dark:text-rose-300'
        }`}
      >
        <div className="flex items-center gap-1.5">
          {allPassed ? (
            <CheckCircle2 className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />
          ) : (
            <XCircle className="h-4 w-4 text-rose-600 dark:text-rose-400" />
          )}
          <span>
            {allPassed
              ? `全部通过 ${summary.passed}/${summary.total}`
              : `失败 ${summary.failed} 项 / 共 ${summary.total} 项`}
          </span>
        </div>
        <button
          type="button"
          onClick={onEditRules}
          className="text-[11px] underline opacity-80 hover:opacity-100 cursor-pointer"
        >
          编辑规则
        </button>
      </div>

      <div className="rounded-xl border border-slate-200 dark:border-slate-800 overflow-x-auto bg-white dark:bg-slate-900">
        <table className="w-full text-left text-xs border-collapse">
          <thead className="bg-slate-50 dark:bg-slate-850 border-b border-slate-200 dark:border-slate-800 text-[11px] font-semibold text-slate-500 dark:text-slate-400">
            <tr>
              <th className="py-2 px-3 w-16">结果</th>
              <th className="py-2 px-3">规则</th>
              <th className="py-2 px-3">实际值</th>
              <th className="py-2 px-3">期望值</th>
              <th className="py-2 px-3">说明</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
            {summary.results.map((item) => (
              <tr key={item.rule.id} className="hover:bg-slate-50/70 dark:hover:bg-slate-850/40">
                <td className="py-2 px-3 whitespace-nowrap">
                  {item.passed ? (
                    <span className="inline-flex items-center gap-1 text-[11px] font-semibold text-emerald-700 dark:text-emerald-400">
                      <CheckCircle2 className="h-3.5 w-3.5" />
                      通过
                    </span>
                  ) : (
                    <span className="inline-flex items-center gap-1 text-[11px] font-semibold text-rose-700 dark:text-rose-400">
                      <XCircle className="h-3.5 w-3.5" />
                      失败
                    </span>
                  )}
                </td>
                <td className="py-2 px-3 font-mono text-[11px] text-slate-800 dark:text-slate-200">
                  {describeAssertionRule(item.rule)}
                </td>
                <td className="py-2 px-3 font-mono text-[11px] text-slate-600 dark:text-slate-300 break-all max-w-[220px]">
                  {item.actual || <span className="text-slate-400">(空)</span>}
                </td>
                <td className="py-2 px-3 font-mono text-[11px] text-slate-600 dark:text-slate-300 break-all max-w-[180px]">
                  {item.rule.operator === 'exists' ? (
                    <span className="text-slate-400">—</span>
                  ) : (
                    item.expectedResolved || <span className="text-slate-400">(空)</span>
                  )}
                </td>
                <td className="py-2 px-3 text-[11px] text-slate-500 dark:text-slate-400">
                  {item.message}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}
