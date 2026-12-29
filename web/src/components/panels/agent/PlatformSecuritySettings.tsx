import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from 'react'
import { ArrowDown, ArrowUp, ChevronDown, ChevronUp, Loader2, Plus, RotateCcw, Scale, ShieldAlert, Timer, X } from 'lucide-react'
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

type PermissionEffect = 'allow' | 'ask' | 'deny'

type PermissionRuleItem = {
  action: string
  resource: string
  effect: PermissionEffect
  reason: string
}

type PermissionPolicyResponse = {
  policy?: {
    default_effect?: PermissionEffect
    rules?: PermissionRuleItem[]
    explicit_actions?: string[]
  }
}

type AlwaysAllowGrantItem = {
  rule_id: string
  bot_id: string
  action: string
  resource: string
  reason: string
  updated_at?: number
}

type AlwaysAllowListResponse = {
  grants?: AlwaysAllowGrantItem[]
}

type RiskReviewerPolicyResponse = {
  policy?: {
    enabled?: boolean
    auto_approve_low_risk?: boolean
    auto_deny_critical?: boolean
    timeout_seconds?: number
    review_actions?: string[]
    never_auto_approve_actions?: string[]
  }
}

const DEFAULT_RISK_ACTIONS = [
  'sandbox_shell',
  'sandbox_diff:export_patch',
  'cloud_call',
  'mcp:call',
  'browser_click',
  'browser_type',
]

const PERMISSION_ACTION_SUGGESTIONS = [
  'cloud_call',
  'sandbox_shell',
  'sandbox_shell:publish',
  'sandbox_edit',
  'sandbox_write',
  'sandbox_diff:export_patch',
  'mcp:call',
  'run_python',
  'read_file',
  'browser_open',
  'browser_click',
  'browser_type',
  'browser_download',
  'save_memory',
  'save_script_skill',
  'delete_script_skill',
  'create_bot',
  'mcp_*',
  '*',
]

const EFFECT_BADGE_CLASS: Record<PermissionEffect, string> = {
  deny: 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/40 dark:text-rose-300 dark:border-rose-800',
  ask: 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/40 dark:text-amber-300 dark:border-amber-800',
  allow: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-800',
}

const EFFECT_LABEL: Record<PermissionEffect, string> = {
  deny: '拒绝',
  ask: '审批',
  allow: '放行',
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

  const [savedPermDefault, setSavedPermDefault] = useState<PermissionEffect>('allow')
  const [permDefault, setPermDefault] = useState<PermissionEffect>('allow')
  const [savedPermRules, setSavedPermRules] = useState<PermissionRuleItem[]>([])
  const [permRules, setPermRules] = useState<PermissionRuleItem[]>([])
  const [explicitActions, setExplicitActions] = useState<string[]>([])
  const [newRuleAction, setNewRuleAction] = useState('')
  const [newRuleResource, setNewRuleResource] = useState('*')
  const [newRuleEffect, setNewRuleEffect] = useState<PermissionEffect>('ask')
  const [newRuleReason, setNewRuleReason] = useState('')
  const [savingPerm, setSavingPerm] = useState(false)
  const [permNotice, setPermNotice] = useState<{ ok: boolean; text: string } | null>(null)
  const [alwaysGrants, setAlwaysGrants] = useState<AlwaysAllowGrantItem[]>([])
  const [revokingRuleId, setRevokingRuleId] = useState<string | null>(null)
  const [savedRiskEnabled, setSavedRiskEnabled] = useState(false)
  const [riskEnabled, setRiskEnabled] = useState(false)
  const [savedRiskAutoApprove, setSavedRiskAutoApprove] = useState(false)
  const [riskAutoApprove, setRiskAutoApprove] = useState(false)
  const [savedRiskAutoDeny, setSavedRiskAutoDeny] = useState(false)
  const [riskAutoDeny, setRiskAutoDeny] = useState(false)
  const [savedRiskTimeout, setSavedRiskTimeout] = useState(8)
  const [riskTimeout, setRiskTimeout] = useState(8)
  const [savedRiskActionsText, setSavedRiskActionsText] = useState(DEFAULT_RISK_ACTIONS.join(', '))
  const [riskActionsText, setRiskActionsText] = useState(DEFAULT_RISK_ACTIONS.join(', '))
  const [savingRisk, setSavingRisk] = useState(false)
  const [riskNotice, setRiskNotice] = useState<{ ok: boolean; text: string } | null>(null)
  const [showKeywords, setShowKeywords] = useState(false)
  const [showPermRules, setShowPermRules] = useState(false)
  const initializedPermRulesRef = useRef(false)
  const prevKeywordsDirtyRef = useRef(false)
  const prevPermDirtyRef = useRef(false)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setLoadError('')
    setPolicyNotice(null)
    setKeywordsNotice(null)
    setPermNotice(null)
    setRiskNotice(null)
    Promise.all([
      settingsRequest<ApprovalPolicyResponse>('/api/agent/security/approval-policy', { signal: controller.signal }),
      settingsRequest<HighRiskKeywordsResponse>('/api/agent/security/high-risk-keywords', { signal: controller.signal }),
      settingsRequest<PermissionPolicyResponse>('/api/agent/security/permission-policy', { signal: controller.signal }).catch(
        () => ({ policy: { default_effect: 'allow' as PermissionEffect, rules: [], explicit_actions: [] } }),
      ),
      settingsRequest<AlwaysAllowListResponse>('/api/agent/security/permission-always-allows', { signal: controller.signal }).catch(
        () => ({ grants: [] }),
      ),
      settingsRequest<RiskReviewerPolicyResponse>('/api/agent/security/risk-reviewer', { signal: controller.signal }).catch(
        () => ({
          policy: {
            enabled: false,
            auto_approve_low_risk: false,
            auto_deny_critical: false,
            timeout_seconds: 8,
            review_actions: DEFAULT_RISK_ACTIONS,
          },
        }),
      ),
    ])
      .then(([approvalRes, keywordsRes, permRes, alwaysRes, riskRes]) => {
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

        const rawDefault = permRes?.policy?.default_effect
        const nextPermDefault: PermissionEffect =
          rawDefault === 'allow' || rawDefault === 'ask' || rawDefault === 'deny' ? rawDefault : 'allow'
        const nextPermRules: PermissionRuleItem[] = Array.isArray(permRes?.policy?.rules)
          ? permRes.policy.rules.map((r) => ({
              action: String(r.action || '').trim(),
              resource: String(r.resource || '*').trim() || '*',
              effect: r.effect === 'allow' || r.effect === 'ask' || r.effect === 'deny' ? r.effect : 'ask',
              reason: String(r.reason || '').trim(),
            })).filter((r) => r.action.length > 0)
          : []
        const nextExplicit = Array.isArray(permRes?.policy?.explicit_actions) ? permRes.policy.explicit_actions : []
        setSavedPermDefault(nextPermDefault)
        setPermDefault(nextPermDefault)
        setSavedPermRules(nextPermRules)
        setPermRules(nextPermRules)
        const nextGrants = Array.isArray(alwaysRes?.grants) ? alwaysRes.grants : []
        setExplicitActions(nextExplicit)
        setAlwaysGrants(nextGrants)
        if (!initializedPermRulesRef.current) {
          initializedPermRulesRef.current = true
          if (nextPermDefault !== 'allow' || nextPermRules.length > 0 || nextGrants.length > 0) {
            setShowPermRules(true)
          }
        }
        const rp = riskRes?.policy
        const nextRiskEnabled = Boolean(rp?.enabled)
        const nextRiskAutoApprove = Boolean(rp?.auto_approve_low_risk)
        const nextRiskAutoDeny = Boolean(rp?.auto_deny_critical)
        const nextRiskTimeout =
          typeof rp?.timeout_seconds === 'number' && Number.isFinite(rp.timeout_seconds)
            ? Math.max(2, Math.min(20, rp.timeout_seconds))
            : 8
        const nextRiskActions = Array.isArray(rp?.review_actions)
          ? rp.review_actions.map((s) => String(s || '').trim()).filter(Boolean).join(', ')
          : DEFAULT_RISK_ACTIONS.join(', ')
        setSavedRiskEnabled(nextRiskEnabled)
        setRiskEnabled(nextRiskEnabled)
        setSavedRiskAutoApprove(nextRiskAutoApprove)
        setRiskAutoApprove(nextRiskAutoApprove)
        setSavedRiskAutoDeny(nextRiskAutoDeny)
        setRiskAutoDeny(nextRiskAutoDeny)
        setSavedRiskTimeout(nextRiskTimeout)
        setRiskTimeout(nextRiskTimeout)
        setSavedRiskActionsText(nextRiskActions)
        setRiskActionsText(nextRiskActions)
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
  const permDirty =
    permDefault !== savedPermDefault || JSON.stringify(permRules) !== JSON.stringify(savedPermRules)
  const riskDirty =
    riskEnabled !== savedRiskEnabled ||
    riskAutoApprove !== savedRiskAutoApprove ||
    riskAutoDeny !== savedRiskAutoDeny ||
    riskTimeout !== savedRiskTimeout ||
    riskActionsText.trim() !== savedRiskActionsText.trim()
  const anyDirty = policyDirty || keywordsDirty || permDirty || riskDirty

  useEffect(() => {
    onDirtyChange?.(anyDirty)
  }, [anyDirty, onDirtyChange])

  useEffect(() => {
    if (keywordsDirty && !prevKeywordsDirtyRef.current) {
      setShowKeywords(true)
    }
    prevKeywordsDirtyRef.current = keywordsDirty
  }, [keywordsDirty])

  useEffect(() => {
    if (permDirty && !prevPermDirtyRef.current) {
      setShowPermRules(true)
    }
    prevPermDirtyRef.current = permDirty
  }, [permDirty])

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

  function addPermissionRule() {
    const action = newRuleAction.trim()
    if (!action) return
    setPermNotice(null)
    const resource = newRuleResource.trim() || '*'
    setPermRules((prev) => [
      ...prev,
      { action, resource, effect: newRuleEffect, reason: newRuleReason.trim() },
    ])
    setNewRuleAction('')
    setNewRuleResource('*')
    setNewRuleEffect('ask')
    setNewRuleReason('')
  }

  function removePermissionRule(idx: number) {
    setPermNotice(null)
    setPermRules((prev) => prev.filter((_, i) => i !== idx))
  }

  function movePermissionRule(idx: number, delta: -1 | 1) {
    setPermNotice(null)
    setPermRules((prev) => {
      const target = idx + delta
      if (target < 0 || target >= prev.length) return prev
      const next = [...prev]
      const [item] = next.splice(idx, 1)
      next.splice(target, 0, item)
      return next
    })
  }

  async function revokeAlwaysGrant(ruleId: string) {
    if (revokingRuleId) return
    setRevokingRuleId(ruleId)
    setPermNotice(null)
    try {
      await settingsRequest(`/api/agent/security/permission-always-allows/${encodeURIComponent(ruleId)}`, {
        method: 'DELETE',
      })
      setAlwaysGrants((prev) => prev.filter((item) => item.rule_id !== ruleId))
      setPermNotice({ ok: true, text: '已撤销该「始终允许」授权' })
    } catch (err) {
      setPermNotice({ ok: false, text: `撤销失败：${err instanceof Error ? err.message : '未知错误'}` })
    } finally {
      setRevokingRuleId(null)
    }
  }

  async function savePermissionPolicy(): Promise<boolean> {
    if (savingPerm) return false
    setSavingPerm(true)
    setPermNotice(null)
    try {
      const saved = await settingsRequest<PermissionPolicyResponse>('/api/agent/security/permission-policy', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ default_effect: permDefault, rules: permRules }),
      })
      const rawDef = saved?.policy?.default_effect
      const nextDef: PermissionEffect =
        rawDef === 'allow' || rawDef === 'ask' || rawDef === 'deny' ? rawDef : permDefault
      const nextRules = Array.isArray(saved?.policy?.rules) ? saved.policy.rules : permRules
      setSavedPermDefault(nextDef)
      setPermDefault(nextDef)
      setSavedPermRules(nextRules)
      setPermRules(nextRules)
      setPermNotice({ ok: true, text: `已保存跨工具权限策略（${nextRules.length} 条规则）` })
      return true
    } catch (err) {
      setPermNotice({ ok: false, text: `保存失败：${err instanceof Error ? err.message : '未知错误'}` })
      return false
    } finally {
      setSavingPerm(false)
    }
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

  async function saveRiskReviewerPolicy(): Promise<boolean> {
    if (savingRisk) return false
    setSavingRisk(true)
    setRiskNotice(null)
    try {
      const clampedTimeout = Number.isFinite(riskTimeout) ? Math.max(2, Math.min(20, riskTimeout)) : 8
      const parsedActions = riskActionsText
        .split(/[\s,;]+/)
        .map((s) => s.trim())
        .filter(Boolean)
      const saved = await settingsRequest<RiskReviewerPolicyResponse>('/api/agent/security/risk-reviewer', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          enabled: riskEnabled,
          auto_approve_low_risk: riskAutoApprove,
          auto_deny_critical: riskAutoDeny,
          timeout_seconds: clampedTimeout,
          review_actions: parsedActions,
        }),
      })
      const sp = saved?.policy
      const nextEnabled = Boolean(sp?.enabled ?? riskEnabled)
      const nextAutoApprove = Boolean(sp?.auto_approve_low_risk ?? riskAutoApprove)
      const nextAutoDeny = Boolean(sp?.auto_deny_critical ?? riskAutoDeny)
      const nextTimeout = typeof sp?.timeout_seconds === 'number' ? sp.timeout_seconds : clampedTimeout
      const nextActionsText = Array.isArray(sp?.review_actions)
        ? sp.review_actions.join(', ')
        : parsedActions.join(', ')
      setSavedRiskEnabled(nextEnabled)
      setRiskEnabled(nextEnabled)
      setSavedRiskAutoApprove(nextAutoApprove)
      setRiskAutoApprove(nextAutoApprove)
      setSavedRiskAutoDeny(nextAutoDeny)
      setRiskAutoDeny(nextAutoDeny)
      setSavedRiskTimeout(nextTimeout)
      setRiskTimeout(nextTimeout)
      setSavedRiskActionsText(nextActionsText)
      setRiskActionsText(nextActionsText)
      setRiskNotice({ ok: true, text: '已保存高危操作智能预审策略' })
      return true
    } catch (err) {
      setRiskNotice({ ok: false, text: `保存失败：${err instanceof Error ? err.message : '未知错误'}` })
      return false
    } finally {
      setSavingRisk(false)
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
      if (permDirty) {
        ok = (await savePermissionPolicy()) && ok
      }
      if (riskDirty) {
        ok = (await saveRiskReviewerPolicy()) && ok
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

  const controlsDisabled = disabled || savingPolicy || savingKeywords || savingPerm || savingRisk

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
                统一持久化门禁策略：主对话命中高危审批或 OAuth 时立即保存检查点挂起并释放线程，有效期内可随时审批（支持改参或附带反馈）唤醒续跑。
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
              兼容短等窗口（秒，5–300，仅遗留内存通道生效）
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
            <p className="mt-1 text-[11px] leading-4 text-slate-500 dark:text-slate-400">
              主对话已统一采用立即持久化挂起，此项仅用于兼容非持久化内存通道。
            </p>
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

      {/* 卡片 2: 高危破坏性接口拦截关键词 (collapsible) */}
      <section className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900 space-y-4">
        <div
          className={`flex flex-wrap items-start justify-between gap-2 ${
            showKeywords ? 'border-b border-slate-100 pb-3 dark:border-slate-800' : ''
          }`}
        >
          <div className="flex items-start gap-2 min-w-0 flex-1">
            <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-rose-500" />
            <div>
              <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">高危接口拦截词</h4>
              <p className="mt-0.5 text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                匹配接口名或方法前缀中的敏感动词（如删除、销毁、踢人、禁言等），命中后必须经人工高危审批方可继续执行。
              </p>
            </div>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            {keywordsDirty && (
              <span className="shrink-0 rounded-md bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:bg-amber-950/40 dark:text-amber-300">
                未保存修改
              </span>
            )}
            <span className="rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
              已配置 {keywords.length} 项
            </span>
            <Button
              type="button"
              size="sm"
              variant="outline"
              aria-expanded={showKeywords}
              onClick={() => setShowKeywords((v) => !v)}
              className="h-7 px-2 text-[11px] gap-1 cursor-pointer"
            >
              <span>{showKeywords ? '收起' : '展开'}</span>
              {showKeywords ? (
                <ChevronUp className="h-3 w-3" />
              ) : (
                <ChevronDown className="h-3 w-3" />
              )}
            </Button>
          </div>
        </div>

        {showKeywords && (
        <>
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
        </>
        )}
      </section>

      {/* 卡片 3: 跨工具声明式权限规则格 (collapsible) */}
      <section className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900 space-y-4">
        <div
          className={`flex flex-wrap items-start justify-between gap-2 ${
            showPermRules ? 'border-b border-slate-100 pb-3 dark:border-slate-800' : ''
          }`}
        >
          <div className="flex items-start gap-2 min-w-0 flex-1">
            <Scale className="mt-0.5 h-4 w-4 shrink-0 text-indigo-600 dark:text-indigo-400" />
            <div>
              <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">跨工具权限规则格</h4>
              <p className="mt-0.5 text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                统一管控 cloud_call、sandbox_shell、browser_*、mcp_*、记忆与技能等工具；按顺序后匹配优先，多资源聚合遵循 deny &gt; ask &gt; allow。
              </p>
            </div>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            {permDirty && (
              <span className="shrink-0 rounded-md bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:bg-amber-950/40 dark:text-amber-300">
                未保存修改
              </span>
            )}
            <span className="rounded-md bg-slate-100 px-2 py-0.5 text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
              默认{EFFECT_LABEL[permDefault]} · {permRules.length} 条规则 · {alwaysGrants.length} 项授权
            </span>
            <Button
              type="button"
              size="sm"
              variant="outline"
              aria-expanded={showPermRules}
              onClick={() => setShowPermRules((v) => !v)}
              className="h-7 px-2 text-[11px] gap-1 cursor-pointer"
            >
              <span>{showPermRules ? '收起' : '展开'}</span>
              {showPermRules ? (
                <ChevronUp className="h-3 w-3" />
              ) : (
                <ChevronDown className="h-3 w-3" />
              )}
            </Button>
          </div>
        </div>

        {showPermRules && (
        <>
        <fieldset disabled={controlsDisabled} className="space-y-3">
          <div className="flex flex-wrap items-center gap-3">
            <label htmlFor="permission-default-effect" className="text-xs font-medium text-slate-700 dark:text-slate-300">
              未命中规则时默认策略
            </label>
            <select
              id="permission-default-effect"
              value={permDefault}
              onChange={(e) => {
                setPermNotice(null)
                setPermDefault(e.target.value as PermissionEffect)
              }}
              className={`${inputClass} w-auto min-w-[140px]`}
            >
              <option value="allow">默认放行 (allow)</option>
              <option value="ask">默认审批 (ask)</option>
              <option value="deny">默认拒绝 (deny)</option>
            </select>
          </div>

          {explicitActions.length > 0 && (
            <div className="rounded-lg border border-slate-200/80 bg-slate-50/70 px-3 py-2 text-[11px] text-slate-600 dark:border-slate-700/70 dark:bg-slate-800/40 dark:text-slate-300">
              <span className="font-medium">显式授权保护：</span>
              <span>以下高敏动作无法被裸 </span>
              <code className="rounded bg-slate-200/70 px-1 font-mono text-[10px] dark:bg-slate-700">action="*"</code>
              <span> 放行，必须显式配置：</span>
              <span className="font-mono text-[10px] text-slate-700 dark:text-slate-200">
                {explicitActions.join(', ')}
              </span>
            </div>
          )}

          {permRules.length === 0 ? (
            <p className="text-xs text-slate-400 dark:text-slate-500">
              当前未配置自定义规则（仅使用默认策略与内建安全守卫）。
            </p>
          ) : (
            <div className="overflow-x-auto rounded-lg border border-slate-200/90 dark:border-slate-700/80">
              <table className="w-full text-left text-xs">
                <thead className="bg-slate-50 text-[11px] text-slate-500 dark:bg-slate-800/70 dark:text-slate-400">
                  <tr>
                    <th className="px-2.5 py-2 font-medium">#</th>
                    <th className="px-2.5 py-2 font-medium">动作 (action)</th>
                    <th className="px-2.5 py-2 font-medium">资源通配 (resource)</th>
                    <th className="px-2.5 py-2 font-medium">策略</th>
                    <th className="px-2.5 py-2 font-medium">说明</th>
                    <th className="px-2.5 py-2 text-right font-medium">操作</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                  {permRules.map((rule, idx) => (
                    <tr key={`${rule.action}-${rule.resource}-${idx}`} className="hover:bg-slate-50/60 dark:hover:bg-slate-800/30">
                      <td className="px-2.5 py-2 font-mono text-[11px] text-slate-400">{idx + 1}</td>
                      <td className="px-2.5 py-2 font-mono text-[11px] text-slate-800 dark:text-slate-200">{rule.action}</td>
                      <td className="px-2.5 py-2 font-mono text-[11px] text-slate-600 dark:text-slate-300">{rule.resource}</td>
                      <td className="px-2.5 py-2">
                        <span className={`inline-flex rounded-md border px-1.5 py-0.5 text-[10px] font-medium ${EFFECT_BADGE_CLASS[rule.effect]}`}>
                          {EFFECT_LABEL[rule.effect]} ({rule.effect})
                        </span>
                      </td>
                      <td className="px-2.5 py-2 text-[11px] text-slate-500 dark:text-slate-400 max-w-[200px] truncate" title={rule.reason}>
                        {rule.reason || '—'}
                      </td>
                      <td className="px-2.5 py-2">
                        <div className="flex items-center justify-end gap-1">
                          <button
                            type="button"
                            aria-label={`上移规则 ${idx + 1}`}
                            disabled={idx === 0}
                            onClick={() => movePermissionRule(idx, -1)}
                            className="rounded p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 disabled:opacity-30 dark:hover:bg-slate-800 cursor-pointer"
                          >
                            <ArrowUp className="h-3 w-3" />
                          </button>
                          <button
                            type="button"
                            aria-label={`下移规则 ${idx + 1}`}
                            disabled={idx === permRules.length - 1}
                            onClick={() => movePermissionRule(idx, 1)}
                            className="rounded p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 disabled:opacity-30 dark:hover:bg-slate-800 cursor-pointer"
                          >
                            <ArrowDown className="h-3 w-3" />
                          </button>
                          <button
                            type="button"
                            aria-label={`移除规则 ${idx + 1}`}
                            onClick={() => removePermissionRule(idx)}
                            className="rounded p-1 text-slate-400 hover:bg-rose-50 hover:text-rose-600 dark:hover:bg-rose-950/40 cursor-pointer"
                          >
                            <X className="h-3 w-3" />
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          <div className="grid grid-cols-1 gap-2 sm:grid-cols-12 items-center pt-1">
            <datalist id="permission-action-options">
              {PERMISSION_ACTION_SUGGESTIONS.map((act) => (
                <option key={act} value={act} />
              ))}
            </datalist>
            <input
              type="text"
              list="permission-action-options"
              aria-label="新增规则动作"
              value={newRuleAction}
              placeholder="action（如 sandbox_shell）"
              onChange={(e) => setNewRuleAction(e.target.value)}
              className={`${inputClass} sm:col-span-3 font-mono`}
            />
            <input
              type="text"
              aria-label="新增规则资源通配符"
              value={newRuleResource}
              placeholder="resource（如 rm * 或 *）"
              onChange={(e) => setNewRuleResource(e.target.value)}
              className={`${inputClass} sm:col-span-3 font-mono`}
            />
            <select
              aria-label="新增规则策略"
              value={newRuleEffect}
              onChange={(e) => setNewRuleEffect(e.target.value as PermissionEffect)}
              className={`${inputClass} sm:col-span-2`}
            >
              <option value="deny">拒绝 (deny)</option>
              <option value="ask">审批 (ask)</option>
              <option value="allow">放行 (allow)</option>
            </select>
            <input
              type="text"
              aria-label="新增规则说明"
              value={newRuleReason}
              placeholder="原因说明（可选）"
              onChange={(e) => setNewRuleReason(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault()
                  addPermissionRule()
                }
              }}
              className={`${inputClass} sm:col-span-2`}
            />
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={addPermissionRule}
              disabled={!newRuleAction.trim()}
              className="h-9 rounded-xl px-3 text-xs sm:col-span-2 cursor-pointer"
            >
              <Plus className="mr-1 h-3.5 w-3.5" />
              添加规则
            </Button>
          </div>
        </fieldset>

        {(!managedByParent || permNotice) && (
          <div className="flex flex-wrap items-center gap-3">
            {!managedByParent && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={controlsDisabled || !permDirty}
                onClick={() => void savePermissionPolicy()}
              >
                {savingPerm && <Loader2 className="mr-2 h-3.5 w-3.5 animate-spin" />}
                保存权限规则
              </Button>
            )}
            {permNotice && (
              <span
                role="status"
                className={`text-xs ${permNotice.ok ? 'text-emerald-700 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'}`}
              >
                {permNotice.text}
              </span>
            )}
          </div>
        )}

        <div className="border-t border-slate-100 pt-3 dark:border-slate-800 space-y-2">
          <div className="flex items-center justify-between">
            <h5 className="text-[11px] font-semibold text-slate-700 dark:text-slate-300">
              已记住的「始终允许」授权
            </h5>
            <span className="text-[10px] text-slate-400 dark:text-slate-500">
              仅用于自动放行 ask 规则，永远不会覆盖显式 deny
            </span>
          </div>
          {alwaysGrants.length === 0 ? (
            <p className="text-[11px] text-slate-400 dark:text-slate-500">
              暂无已记住的「始终允许」授权。
            </p>
          ) : (
            <div className="space-y-1.5">
              {alwaysGrants.map((grant) => (
                <div
                  key={grant.rule_id}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200/80 bg-slate-50/70 px-3 py-1.5 text-[11px] dark:border-slate-700/70 dark:bg-slate-800/40"
                >
                  <div className="flex flex-wrap items-center gap-2 font-mono text-slate-700 dark:text-slate-200">
                    <span className="font-semibold">{grant.action}</span>
                    <span className="text-slate-400">:</span>
                    <span>{grant.resource}</span>
                    <span className="rounded bg-slate-200/70 px-1.5 py-0.5 text-[10px] text-slate-600 dark:bg-slate-700 dark:text-slate-300">
                      {grant.bot_id === '*' ? '全局' : grant.bot_id}
                    </span>
                  </div>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={controlsDisabled || revokingRuleId === grant.rule_id}
                    onClick={() => void revokeAlwaysGrant(grant.rule_id)}
                    className="h-7 rounded-lg px-2.5 text-[11px] text-rose-600 hover:bg-rose-50 dark:text-rose-400 dark:hover:bg-rose-950/40 cursor-pointer"
                  >
                    {revokingRuleId === grant.rule_id ? '撤销中...' : '撤销'}
                  </Button>
                </div>
              ))}
            </div>
          )}
        </div>
        </>
        )}
      </section>

      {/* 卡片 4: 高危操作智能预审（LLM Risk Reviewer） */}
      <section className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900 space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-2 border-b border-slate-100 pb-3 dark:border-slate-800">
          <div className="flex items-start gap-2">
            <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
            <div>
              <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">高危操作智能预审（LLM Risk Reviewer）</h4>
              <p className="mt-0.5 text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                仅对命中 <code className="font-mono">ask</code> 的工具调用执行规则快筛与模型预审，超时或解析失败时一律兜底转人工审批；永远不会覆盖显式 <code className="font-mono">deny</code>。
              </p>
            </div>
          </div>
          {riskDirty && (
            <span className="shrink-0 rounded-md bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:bg-amber-950/40 dark:text-amber-300">
              未保存
            </span>
          )}
        </div>

        <fieldset disabled={controlsDisabled} className="space-y-3 text-xs">
          <label className="flex cursor-pointer items-center justify-between gap-3 rounded-lg border border-slate-200/80 bg-slate-50/60 px-3 py-2.5 dark:border-slate-800 dark:bg-slate-950/40">
            <div>
              <div className="font-medium text-slate-800 dark:text-slate-200">启用智能风险预审</div>
              <div className="text-[11px] text-slate-500 dark:text-slate-400">对敏感审批调用补充风险分级、依据与快筛结论（自动脱敏密钥参数）</div>
            </div>
            <input
              type="checkbox"
              aria-label="启用高危操作智能预审"
              checked={riskEnabled}
              onChange={(e) => setRiskEnabled(e.target.checked)}
              className="h-4 w-4 accent-blue-600 shrink-0"
            />
          </label>

          {riskEnabled && (
            <div className="space-y-3 pl-0.5">
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <label className="flex cursor-pointer items-start gap-2 rounded-lg border border-slate-200/70 p-2.5 dark:border-slate-800">
                  <input
                    type="checkbox"
                    checked={riskAutoApprove}
                    onChange={(e) => setRiskAutoApprove(e.target.checked)}
                    className="mt-0.5 h-3.5 w-3.5 accent-emerald-600"
                  />
                  <span className="text-[11px] leading-5 text-slate-700 dark:text-slate-300">
                    <span className="font-medium block">低风险自动放行</span>
                    仅非网页污染且非强显式保护动作（如导出补丁、发布文件、填密等始终人工确认）
                  </span>
                </label>

                <label className="flex cursor-pointer items-start gap-2 rounded-lg border border-slate-200/70 p-2.5 dark:border-slate-800">
                  <input
                    type="checkbox"
                    checked={riskAutoDeny}
                    onChange={(e) => setRiskAutoDeny(e.target.checked)}
                    className="mt-0.5 h-3.5 w-3.5 accent-rose-600"
                  />
                  <span className="text-[11px] leading-5 text-slate-700 dark:text-slate-300">
                    <span className="font-medium block">极高风险自动拦截</span>
                    对明确反弹 Shell、rm -rf /、DROP TABLE 等 critical 动作直接拒绝
                  </span>
                </label>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-[180px_1fr]">
                <label className="space-y-1 block">
                  <span className="text-[11px] font-medium text-slate-700 dark:text-slate-300">
                    预审超时（秒）
                  </span>
                  <input
                    type="number"
                    min={2}
                    max={20}
                    step={0.5}
                    aria-label="预审超时秒数"
                    value={riskTimeout}
                    onChange={(e) => setRiskTimeout(Number(e.target.value))}
                    className={inputClass}
                  />
                  <span className="text-[10px] text-slate-400">范围 2–20 秒（超时转人工）</span>
                </label>

                <label className="space-y-1 block">
                  <span className="text-[11px] font-medium text-slate-700 dark:text-slate-300">
                    参与预审的动作列表（逗号或换行分隔）
                  </span>
                  <input
                    type="text"
                    aria-label="参与预审的动作列表"
                    value={riskActionsText}
                    onChange={(e) => setRiskActionsText(e.target.value)}
                    placeholder={DEFAULT_RISK_ACTIONS.join(', ')}
                    className={`${inputClass} font-mono`}
                  />
                </label>
              </div>
            </div>
          )}
        </fieldset>

        {(!managedByParent || riskNotice) && (
          <div className="flex flex-wrap items-center gap-3">
            {!managedByParent && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={controlsDisabled || !riskDirty}
                onClick={() => void saveRiskReviewerPolicy()}
              >
                {savingRisk && <Loader2 className="mr-2 h-3.5 w-3.5 animate-spin" />}
                保存预审策略
              </Button>
            )}
            {riskNotice && (
              <span
                role="status"
                className={`text-xs ${riskNotice.ok ? 'text-emerald-700 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'}`}
              >
                {riskNotice.text}
              </span>
            )}
          </div>
        )}
      </section>
    </div>
  )
})
