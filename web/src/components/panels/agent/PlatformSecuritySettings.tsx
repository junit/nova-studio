import { forwardRef, useEffect, useImperativeHandle, useState } from 'react'
import { Loader2, Plus, RotateCcw, ShieldAlert, Timer, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { settingsRequest } from '@/lib/agent-settings'

const inputClass =
  'h-9 w-full rounded-xl border border-slate-200 bg-white px-3 text-xs text-slate-900 transition-colors placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/20 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:placeholder:text-slate-500'

type ApprovalPolicyResponse = {
  policy?: {
    inline_wait_seconds?: number
    ttl_hours?: number
  }
}

type HighRiskKeywordsResponse = {
  keywords?: string[]
  default_keywords?: string[]
}

export interface PlatformSecuritySettingsHandle {
  save: () => Promise<boolean>
  reload: () => void
}

export interface PlatformSecuritySettingsProps {
  disabled?: boolean
  managedByParent?: boolean
  onDirtyChange?: (dirty: boolean) => void
}

export const PlatformSecuritySettings = forwardRef<
  PlatformSecuritySettingsHandle,
  PlatformSecuritySettingsProps
>(function PlatformSecuritySettings(
  { disabled = false, managedByParent = false, onDirtyChange },
  ref,
) {
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [reloadSeq, setReloadSeq] = useState(0)

  const [savedInlineSec, setSavedInlineSec] = useState(60)
  const [savedTtlHours, setSavedTtlHours] = useState(168)
  const [inlineSec, setInlineSec] = useState(60)
  const [ttlHours, setTtlHours] = useState(168)
  const [savingPolicy, setSavingPolicy] = useState(false)
  const [policyNotice, setPolicyNotice] = useState<{ ok: boolean; text: string } | null>(null)

  const [savedKeywords, setSavedKeywords] = useState<string[]>([])
  const [keywords, setKeywords] = useState<string[]>([])
  const [defaultKeywords, setDefaultKeywords] = useState<string[]>([])
  const [keywordInput, setKeywordInput] = useState('')
  const [savingKeywords, setSavingKeywords] = useState(false)
  const [keywordsNotice, setKeywordsNotice] = useState<{ ok: boolean; text: string } | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setLoadError('')
    setPolicyNotice(null)
    setKeywordsNotice(null)
    Promise.all([
      settingsRequest<ApprovalPolicyResponse>('/api/agent/security/approval-policy', { signal: controller.signal }),
      settingsRequest<HighRiskKeywordsResponse>('/api/agent/security/high-risk-keywords', { signal: controller.signal }),
    ])
      .then(([approvalRes, keywordsRes]) => {
        if (controller.signal.aborted) return
        const nextWait =
          typeof approvalRes?.policy?.inline_wait_seconds === 'number'
            ? approvalRes.policy.inline_wait_seconds
            : 60
        const nextTtl =
          typeof approvalRes?.policy?.ttl_hours === 'number'
            ? approvalRes.policy.ttl_hours
            : 168
        setSavedInlineSec(nextWait)
        setSavedTtlHours(nextTtl)
        setInlineSec(nextWait)
        setTtlHours(nextTtl)

        const nextKeywords = Array.isArray(keywordsRes?.keywords) ? keywordsRes.keywords : []
        const nextDefaults = Array.isArray(keywordsRes?.default_keywords) ? keywordsRes.default_keywords : []
        setSavedKeywords(nextKeywords)
        setKeywords(nextKeywords)
        setDefaultKeywords(nextDefaults)
      })
      .catch((cause) => {
        if (!controller.signal.aborted) {
          setLoadError(cause instanceof Error ? cause.message : '加载安全风控配置失败')
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [reloadSeq])

  const policyDirty = inlineSec !== savedInlineSec || ttlHours !== savedTtlHours
  const keywordsDirty = JSON.stringify(keywords) !== JSON.stringify(savedKeywords)
  const anyDirty = policyDirty || keywordsDirty

  useEffect(() => {
    onDirtyChange?.(anyDirty)
  }, [anyDirty, onDirtyChange])

  function addKeyword() {
    const trimmed = keywordInput.trim()
    if (!trimmed) return
    setKeywordsNotice(null)
    if (keywords.some((item) => item.toLowerCase() === trimmed.toLowerCase())) {
      setKeywordInput('')
      setKeywordsNotice({ ok: false, text: `关键词「${trimmed}」已存在` })
      return
    }
    setKeywords([...keywords, trimmed])
    setKeywordInput('')
  }

  function removeKeyword(target: string) {
    setKeywordsNotice(null)
    setKeywords((prev) => prev.filter((item) => item !== target))
  }

  function restoreDefaultKeywords() {
    setKeywordsNotice(null)
    setKeywords([...defaultKeywords])
  }

  async function saveApprovalPolicy(): Promise<boolean> {
    if (savingPolicy) return false
    setSavingPolicy(true)
    setPolicyNotice(null)
    try {
      const waitSec = Number.isFinite(inlineSec) ? Math.max(5, Math.min(300, Math.round(inlineSec))) : 60
      const ttlH = Number.isFinite(ttlHours) ? Math.max(0, Math.min(8760, Math.round(ttlHours))) : 168
      const saved = await settingsRequest<ApprovalPolicyResponse>('/api/agent/security/approval-policy', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ inline_wait_seconds: waitSec, ttl_hours: ttlH }),
      })
      const nextWait = saved?.policy?.inline_wait_seconds ?? waitSec
      const nextTtl = saved?.policy?.ttl_hours ?? ttlH
      setSavedInlineSec(nextWait)
      setSavedTtlHours(nextTtl)
      setInlineSec(nextWait)
      setTtlHours(nextTtl)
      setPolicyNotice({ ok: true, text: '已保存高危操作审批策略' })
      return true
    } catch (err) {
      setPolicyNotice({ ok: false, text: `保存失败：${err instanceof Error ? err.message : '未知错误'}` })
      return false
    } finally {
      setSavingPolicy(false)
    }
  }

  async function saveKeywords(): Promise<boolean> {
    if (savingKeywords) return false
    setSavingKeywords(true)
    setKeywordsNotice(null)
    try {
      const saved = await settingsRequest<{ success: boolean; keywords: string[] }>(
        '/api/agent/security/high-risk-keywords',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ keywords }),
        },
      )
      const next = Array.isArray(saved?.keywords) ? saved.keywords : keywords
      setSavedKeywords(next)
      setKeywords(next)
      setKeywordsNotice({ ok: true, text: `已保存 ${next.length} 项高危拦截关键词规则` })
      return true
    } catch (err) {
      setKeywordsNotice({ ok: false, text: `保存失败：${err instanceof Error ? err.message : '未知错误'}` })
      return false
    } finally {
      setSavingKeywords(false)
    }
  }

  useImperativeHandle(ref, () => ({
    async save() {
      let ok = true
      if (policyDirty) {
        ok = (await saveApprovalPolicy()) && ok
      }
      if (keywordsDirty) {
        ok = (await saveKeywords()) && ok
      }
      return ok
    },
    reload() {
      setReloadSeq((v) => v + 1)
    },
  }))

  if (loading) {
    return (
      <div
        className="rounded-xl border border-slate-200/90 bg-white p-5 text-xs text-slate-500 shadow-xs flex items-center gap-2 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-400"
        role="status"
      >
        <Loader2 className="h-4 w-4 animate-spin" />
        <span>正在加载全局高危审批与拦截规则…</span>
      </div>
    )
  }

  if (loadError) {
    return (
      <div className="rounded-xl border border-rose-200 bg-rose-50/50 p-5 space-y-2 dark:border-rose-900/60 dark:bg-rose-950/20">
        <p role="alert" className="text-xs text-rose-600 dark:text-rose-400">
          读取全局安全策略失败：{loadError}
        </p>
        <Button type="button" size="sm" variant="outline" onClick={() => setReloadSeq((v) => v + 1)}>
          重试加载
        </Button>
      </div>
    )
  }

  const controlsDisabled = disabled || savingPolicy || savingKeywords

  return (
    <div className="space-y-4">
      {/* 卡片 1: 高危操作审批等待与有效期 */}
      <section className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900 space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-2 border-b border-slate-100 pb-3 dark:border-slate-800">
          <div className="flex items-start gap-2">
            <Timer className="mt-0.5 h-4 w-4 shrink-0 text-blue-600 dark:text-blue-400" />
            <div>
              <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">高危操作审批规则</h4>
              <p className="mt-0.5 text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                异步持久化门禁策略：短等窗口内点击批准可原地继续；超时后自动转为持久化挂起并释放线程，有效期内可随时批准唤醒执行。
              </p>
            </div>
          </div>
          {policyDirty && (
            <span className="shrink-0 rounded-md bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:bg-amber-950/40 dark:text-amber-300">
              未保存修改
            </span>
          )}
        </div>

        <fieldset disabled={controlsDisabled} className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div>
            <label htmlFor="approval-inline-wait" className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">
              短等原地继续窗口（秒，5–300）
            </label>
            <input
              id="approval-inline-wait"
              type="number"
              min={5}
              max={300}
              step={5}
              value={Number.isFinite(inlineSec) ? inlineSec : ''}
              onChange={(e) => {
                setPolicyNotice(null)
                setInlineSec(e.target.value === '' ? Number.NaN : e.target.valueAsNumber)
              }}
              className={`${inputClass} font-mono`}
            />
          </div>
          <div>
            <label htmlFor="approval-ttl-hours" className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">
              持久审批有效期（小时，0 表示永不过期）
            </label>
            <input
              id="approval-ttl-hours"
              type="number"
              min={0}
              max={8760}
              step={1}
              value={Number.isFinite(ttlHours) ? ttlHours : ''}
              onChange={(e) => {
                setPolicyNotice(null)
                setTtlHours(e.target.value === '' ? Number.NaN : e.target.valueAsNumber)
              }}
              className={`${inputClass} font-mono`}
            />
          </div>
        </fieldset>

        {(!managedByParent || policyNotice) && (
          <div className="flex flex-wrap items-center gap-3">
            {!managedByParent && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={controlsDisabled || !policyDirty}
                onClick={() => void saveApprovalPolicy()}
              >
                {savingPolicy && <Loader2 className="mr-2 h-3.5 w-3.5 animate-spin" />}
                保存审批策略
              </Button>
            )}
            {policyNotice && (
              <span
                role="status"
                className={`text-xs ${policyNotice.ok ? 'text-emerald-700 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'}`}
              >
                {policyNotice.text}
              </span>
            )}
          </div>
        )}
      </section>

      {/* 卡片 2: 高危破坏性接口拦截关键词 */}
      <section className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900 space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-2 border-b border-slate-100 pb-3 dark:border-slate-800">
          <div className="flex items-start gap-2">
            <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-rose-500" />
            <div>
              <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">高危接口拦截词</h4>
              <p className="mt-0.5 text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                匹配接口名或方法前缀中的敏感动词（如删除、销毁、踢人、禁言等），命中后必须经人工高危审批方可继续执行。
              </p>
            </div>
          </div>
          {keywordsDirty && (
            <span className="shrink-0 rounded-md bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:bg-amber-950/40 dark:text-amber-300">
              未保存修改
            </span>
          )}
        </div>

        <div className="flex flex-wrap gap-1.5">
          {keywords.length === 0 ? (
            <span className="text-xs text-slate-400 dark:text-slate-500">当前未设置任何高危关键词（建议点击“恢复默认”）</span>
          ) : (
            keywords.map((kw) => (
              <span
                key={kw}
                className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 px-2 py-1 font-mono text-[11px] text-slate-800 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
              >
                <span>{kw}</span>
                <button
                  type="button"
                  disabled={controlsDisabled}
                  aria-label={`移除关键词 ${kw}`}
                  onClick={() => removeKeyword(kw)}
                  className="text-slate-400 hover:text-rose-600 disabled:opacity-50 dark:hover:text-rose-400 cursor-pointer"
                >
                  <X className="h-3 w-3" />
                </button>
              </span>
            ))
          )}
        </div>

        <fieldset disabled={controlsDisabled} className="flex flex-wrap items-center gap-2">
          <input
            type="text"
            aria-label="新增高危关键词"
            value={keywordInput}
            placeholder="输入接口前缀或动作关键词，如 Destroy / DeleteUser"
            onChange={(e) => setKeywordInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault()
                addKeyword()
              }
            }}
            className={`${inputClass} sm:max-w-xs font-mono`}
          />
          <Button type="button" size="sm" variant="outline" onClick={addKeyword} disabled={controlsDisabled || !keywordInput.trim()} className="h-9 rounded-xl px-3 text-xs cursor-pointer">
            <Plus className="mr-1 h-3.5 w-3.5" />
            添加关键词
          </Button>
          {defaultKeywords.length > 0 && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={restoreDefaultKeywords}
              disabled={controlsDisabled || JSON.stringify(keywords) === JSON.stringify(defaultKeywords)}
              className="h-9 rounded-xl px-3 text-xs cursor-pointer"
            >
              <RotateCcw className="mr-1 h-3.5 w-3.5" />
              恢复默认
            </Button>
          )}
        </fieldset>

        {(!managedByParent || keywordsNotice) && (
          <div className="flex flex-wrap items-center gap-3">
            {!managedByParent && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={controlsDisabled || !keywordsDirty}
                onClick={() => void saveKeywords()}
              >
                {savingKeywords && <Loader2 className="mr-2 h-3.5 w-3.5 animate-spin" />}
                保存关键词规则
              </Button>
            )}
            {keywordsNotice && (
              <span
                role="status"
                className={`text-xs ${keywordsNotice.ok ? 'text-emerald-700 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'}`}
              >
                {keywordsNotice.text}
              </span>
            )}
          </div>
        )}
      </section>
    </div>
  )
})
