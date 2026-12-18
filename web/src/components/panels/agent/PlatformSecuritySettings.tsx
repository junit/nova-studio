import { useEffect, useState } from 'react'
import { Loader2, Plus, RotateCcw, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { settingsRequest } from '@/lib/agent-settings'

const inputClass =
  'w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'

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

export function PlatformSecuritySettings() {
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
    Promise.all([
      settingsRequest<ApprovalPolicyResponse>('/api/agent/security/approval-policy', { signal: controller.signal }),
      settingsRequest<HighRiskKeywordsResponse>('/api/agent/security/high-risk-keywords', { signal: controller.signal }),
    ])
      .then(([approvalRes, keywordsRes]) => {
        if (controller.signal.aborted) return
        const nextWait = typeof approvalRes?.policy?.inline_wait_seconds === 'number'
          ? approvalRes.policy.inline_wait_seconds
          : 60
        const nextTtl = typeof approvalRes?.policy?.ttl_hours === 'number'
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

  async function saveApprovalPolicy() {
    if (savingPolicy) return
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
    } catch (err) {
      setPolicyNotice({ ok: false, text: `保存失败：${err instanceof Error ? err.message : '未知错误'}` })
    } finally {
      setSavingPolicy(false)
    }
  }

  async function saveKeywords() {
    if (savingKeywords) return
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
    } catch (err) {
      setKeywordsNotice({ ok: false, text: `保存失败：${err instanceof Error ? err.message : '未知错误'}` })
    } finally {
      setSavingKeywords(false)
    }
  }

  if (loading) {
    return (
      <div className="py-4 text-sm text-slate-500 dark:text-slate-400 flex items-center gap-2" role="status">
        <Loader2 className="h-4 w-4 animate-spin" />
        <span>正在加载全局高危审批与拦截规则…</span>
      </div>
    )
  }

  if (loadError) {
    return (
      <div className="py-4 space-y-2">
        <p role="alert" className="text-sm text-rose-600 dark:text-rose-400">
          读取全局安全策略失败：{loadError}
        </p>
        <Button type="button" size="sm" variant="outline" onClick={() => setReloadSeq((v) => v + 1)}>
          重试加载
        </Button>
      </div>
    )
  }

  return (
    <div className="space-y-6">
      {/* 1. 高危操作审批等待与有效期 */}
      <div className="space-y-3">
        <div>
          <h4 className="text-sm font-semibold">高危操作审批等待与有效期</h4>
          <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
            异步持久化门禁策略：短等窗口内点击批准可原地继续；超时后自动转为持久化挂起并释放线程，有效期内可随时批准唤醒执行。
          </p>
        </div>
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div>
            <label htmlFor="approval-inline-wait" className="mb-1.5 block text-sm">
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
              className={inputClass}
            />
          </div>
          <div>
            <label htmlFor="approval-ttl-hours" className="mb-1.5 block text-sm">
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
              className={inputClass}
            />
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={savingPolicy || !policyDirty}
            onClick={() => void saveApprovalPolicy()}
          >
            {savingPolicy && <Loader2 className="mr-2 h-3.5 w-3.5 animate-spin" />}
            保存审批策略
          </Button>
          {policyDirty && !policyNotice && (
            <span className="text-xs text-slate-500 dark:text-slate-400">审批策略有未保存更改</span>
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
      </div>

      {/* 2. 高危破坏性接口拦截关键词 */}
      <div className="border-t border-slate-200 pt-5 dark:border-slate-800 space-y-3">
        <div>
          <h4 className="text-sm font-semibold">高危破坏性接口拦截关键词</h4>
          <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
            匹配接口名或方法前缀中的敏感动词（如删除、销毁、踢人、禁言等），命中后必须经人工高危审批方可继续执行。
          </p>
        </div>

        <div className="flex flex-wrap gap-1.5">
          {keywords.length === 0 ? (
            <span className="text-xs text-slate-400 dark:text-slate-500">当前未设置任何高危关键词（建议点击“恢复默认”）</span>
          ) : (
            keywords.map((kw) => (
              <span
                key={kw}
                className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-slate-100/80 px-2 py-1 font-mono text-xs text-slate-800 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
              >
                <span>{kw}</span>
                <button
                  type="button"
                  aria-label={`移除关键词 ${kw}`}
                  onClick={() => removeKeyword(kw)}
                  className="text-slate-400 hover:text-rose-600 dark:hover:text-rose-400 cursor-pointer"
                >
                  <X className="h-3 w-3" />
                </button>
              </span>
            ))
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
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
          <Button type="button" size="sm" variant="outline" onClick={addKeyword} disabled={!keywordInput.trim()}>
            <Plus className="mr-1 h-3.5 w-3.5" />
            添加关键词
          </Button>
          {defaultKeywords.length > 0 && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={restoreDefaultKeywords}
              disabled={JSON.stringify(keywords) === JSON.stringify(defaultKeywords)}
            >
              <RotateCcw className="mr-1 h-3.5 w-3.5" />
              恢复默认
            </Button>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-3">
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={savingKeywords || !keywordsDirty}
            onClick={() => void saveKeywords()}
          >
            {savingKeywords && <Loader2 className="mr-2 h-3.5 w-3.5 animate-spin" />}
            保存关键词规则
          </Button>
          {keywordsDirty && !keywordsNotice && (
            <span className="text-xs text-slate-500 dark:text-slate-400">关键词规则有未保存更改</span>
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
      </div>
    </div>
  )
}
