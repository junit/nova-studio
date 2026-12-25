import React, { useEffect, useMemo, useState } from 'react'
import { AlertTriangle, Check, Globe, Key, Plus, Search, ShieldCheck, SlidersHorizontal, Trash2, X } from 'lucide-react'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { getTagBadgeStyle, isProductionEnvTag } from '@/components/common/Header'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { extractApiError } from '@/lib/http'
import type { UnifiedProviderProfile } from '@/stores/apiStore'
import { ServiceAuthFields } from '../connect/ServiceAuthFields'
import {
  DEFAULT_SERVICE_AUTH_DRAFT,
  buildServiceAuthPayload,
  hydrateServiceAuthDraft,
  type ServiceAuthDraft,
} from '../connect/authDraft'
import { OFFICIAL_LIVE_REGIONS, OFFICIAL_REGIONS } from './tencentRegions'
import {
  AUTH_SCHEME_LABELS,
  type UnifiedConfigEnv,
  type UnifiedConfigService,
} from './unifiedTypes'

const PRESET_TAGS = ['PROD', 'DEV', 'TEST', 'STAGE', 'PRE']

function allowedSchemesForProtocol(protoId: string): string[] | undefined {
  if (protoId === 'tc_im_v4') return ['tc_im_usersig']
  if (protoId === 'tc_api3') return ['provider_profile', 'tc3_hmac_sha256']
  if (protoId === 'aliyun_acs3') return ['provider_profile', 'aliyun_acs3']
  return [
    'none',
    'endpoint_login',
    'oauth2_client_credentials',
    'hmac_template',
    'provider_profile',
    'bearer',
    'api_key',
    'basic',
    'headers',
    'aws_sigv4',
    'gcp_service_account',
  ]
}

function defaultSchemeForProtocol(protoId: string): string {
  if (protoId === 'tc_im_v4') return 'tc_im_usersig'
  if (protoId === 'tc_api3') return 'provider_profile'
  if (protoId === 'aliyun_acs3') return 'provider_profile'
  return 'none'
}

function buildEnvSummaryParts(env: UnifiedConfigEnv, protoId: string, isLive: boolean): string[] {
  const parts: string[] = [env.endpoint || '自动路由']
  if (env.region) parts.push(`地域: ${env.region}`)
  const cfg = env.auth_config || {}
  const extra = env.extra || {}
  if (protoId === 'tc_im_v4') {
    if (cfg.sdkappid) parts.push(`SDKAppID: ${cfg.sdkappid}`)
    if (cfg.admin_user) parts.push(`管理员: ${cfg.admin_user}`)
    if (extra.delay_sec !== undefined) parts.push(`流控 ${extra.delay_sec}s`)
  }
  if (isLive) {
    if (extra.live_push_domain) parts.push(`推流: ${extra.live_push_domain}`)
    if (extra.live_play_domain) parts.push(`播放: ${extra.live_play_domain}`)
  }
  if (env.auth_scheme === 'api_key' && cfg.name) {
    parts.push(`Key: ${cfg.in === 'query' ? 'query' : 'header'}/${cfg.name}`)
  } else if (env.auth_scheme === 'basic' && cfg.username) {
    parts.push(`用户: ${cfg.username}`)
  } else if (
    (env.auth_scheme === 'oauth2_client_credentials' || env.auth_scheme === 'endpoint_login') &&
    (cfg.token_url || cfg.login_url)
  ) {
    parts.push(`换票: ${cfg.token_url || cfg.login_url}`)
  }
  if (!env.provider_profile_id && env.auth_scheme !== 'none') {
    parts.push(env.has_credentials ? '密钥已加密保存' : '未填密钥')
  }
  if (env.remark) parts.push(env.remark)
  return parts
}

interface ServiceEnvironmentsTabProps {
  service: UnifiedConfigService
  profiles: UnifiedProviderProfile[]
  onRefresh: () => Promise<void>
  onOpenAccounts: (profileId?: string) => void
  onTestEnv: (envId: string) => Promise<void>
  testingEnvId: string | null
  setBanner: (b: { type: 'success' | 'error'; message: string } | null) => void
  showToast: (t: { type: 'success' | 'info' | 'warning' | 'error'; message: string }) => void
}

export const ServiceEnvironmentsTab: React.FC<ServiceEnvironmentsTabProps> = ({
  service,
  profiles,
  onRefresh,
  onOpenAccounts,
  onTestEnv,
  testingEnvId,
  setBanner,
  showToast,
}) => {
  const sid = service.service_id
  const protoId = service.protocol_id
  const isIm = protoId === 'tc_im_v4'
  const isTc3 = protoId === 'tc_api3'
  const isLive = sid === 'live'
  const envs = service.environments || []

  const expectedProvider =
    protoId === 'tc_api3'
      ? 'tencent_cloud'
      : protoId === 'aliyun_acs3'
        ? 'alibaba_cloud'
        : service.provider || ''

  const relevantProfiles = useMemo(() => {
    if (expectedProvider) {
      return profiles.filter((p) => p.provider === expectedProvider)
    }
    return profiles
  }, [profiles, expectedProvider])

  const profileById = useMemo(
    () => new Map(profiles.map((p) => [p.profile_id, p])),
    [profiles]
  )

  const implicitProviderProfile = useMemo(() => {
    if (protoId !== 'tc_api3' && protoId !== 'aliyun_acs3') return null
    const targetProvider = service.provider || (protoId === 'tc_api3' ? 'tencent_cloud' : 'alibaba_cloud')
    const matched = profiles.filter((p) => p.provider === targetProvider)
    if (matched.length === 0) return null
    return matched.find((p) => p.is_active) || matched[0]
  }, [profiles, protoId, service.provider])

  const initialEnv = useMemo(
    () => envs.find((e) => e.is_active) || envs[0] || null,
    // Only used for initial state on mount (component is keyed by service_id).
    // eslint-disable-next-line react-hooks/exhaustive-deps
    []
  )

  const [envSearch, setEnvSearch] = useState('')
  const [isCreating, setIsCreating] = useState(() => !initialEnv)
  const [editingEnvId, setEditingEnvId] = useState<string | null>(() => initialEnv?.env_id ?? null)
  const [envName, setEnvName] = useState(() => initialEnv?.name || '')
  const [envTag, setEnvTag] = useState(() => initialEnv?.tag || 'DEV')
  const [envVisibility, setEnvVisibility] = useState<'tenant' | 'personal'>(
    () => (initialEnv?.visibility === 'personal' ? 'personal' : 'tenant')
  )
  const [envRemark, setEnvRemark] = useState(() => initialEnv?.remark || '')
  const [envEndpoint, setEnvEndpoint] = useState(() =>
    initialEnv
      ? initialEnv.endpoint || ''
      : isIm
        ? 'console.tim.qq.com'
        : isTc3
          ? 'live.tencentcloudapi.com'
          : service.base_url || ''
  )
  const [envRegion, setEnvRegion] = useState(() =>
    initialEnv ? initialEnv.region || '' : isTc3 ? 'ap-guangzhou' : ''
  )
  const [envActivate, setEnvActivate] = useState(() => Boolean(initialEnv?.is_active))
  const [authDraft, setAuthDraft] = useState<ServiceAuthDraft>(() =>
    initialEnv
      ? hydrateServiceAuthDraft(
          initialEnv.auth_scheme || defaultSchemeForProtocol(protoId),
          initialEnv.auth_config || {},
          initialEnv.provider_profile_id || ''
        )
      : {
          ...DEFAULT_SERVICE_AUTH_DRAFT,
          authScheme: defaultSchemeForProtocol(protoId),
          providerProfileId: relevantProfiles[0]?.profile_id || '',
        }
  )
  const [delaySec, setDelaySec] = useState(() =>
    initialEnv?.extra?.delay_sec !== undefined ? String(initialEnv.extra.delay_sec) : '0.05'
  )
  const [livePushDomain, setLivePushDomain] = useState(() => String(initialEnv?.extra?.live_push_domain || ''))
  const [livePlayDomain, setLivePlayDomain] = useState(() => String(initialEnv?.extra?.live_play_domain || ''))
  const [livePushKey, setLivePushKey] = useState('')
  const [livePlayKey, setLivePlayKey] = useState('')
  const [isSaving, setIsSaving] = useState(false)

  const [pendingProd, setPendingProd] = useState<
    | { mode: 'activate'; env: UnifiedConfigEnv }
    | { mode: 'save' }
    | null
  >(null)
  const [pendingDelete, setPendingDelete] = useState<UnifiedConfigEnv | null>(null)

  const hydrateFormFromEnv = (env: UnifiedConfigEnv) => {
    setIsCreating(false)
    setEditingEnvId(env.env_id)
    setEnvName(env.name)
    setEnvTag(env.tag || 'PROD')
    setEnvVisibility(env.visibility === 'personal' ? 'personal' : 'tenant')
    setEnvRemark(env.remark || '')
    setEnvEndpoint(env.endpoint || '')
    setEnvRegion(env.region || '')
    setEnvActivate(Boolean(env.is_active))
    setAuthDraft(
      hydrateServiceAuthDraft(
        env.auth_scheme || defaultSchemeForProtocol(protoId),
        env.auth_config || {},
        env.provider_profile_id || ''
      )
    )
    setDelaySec(env.extra?.delay_sec !== undefined ? String(env.extra.delay_sec) : '0.05')
    setLivePushDomain(String(env.extra?.live_push_domain || ''))
    setLivePlayDomain(String(env.extra?.live_play_domain || ''))
    setLivePushKey('')
    setLivePlayKey('')
  }

  const resetFormForCreate = () => {
    setIsCreating(true)
    setEditingEnvId(null)
    setEnvName('')
    setEnvTag('DEV')
    setEnvVisibility('tenant')
    setEnvRemark('')
    setEnvEndpoint(isIm ? 'console.tim.qq.com' : isTc3 ? 'live.tencentcloudapi.com' : service.base_url || '')
    setEnvRegion(isTc3 ? 'ap-guangzhou' : '')
    setEnvActivate(false)
    setAuthDraft({
      ...DEFAULT_SERVICE_AUTH_DRAFT,
      authScheme: defaultSchemeForProtocol(protoId),
      providerProfileId: relevantProfiles[0]?.profile_id || '',
    })
    setDelaySec('0.05')
    setLivePushDomain('')
    setLivePlayDomain('')
    setLivePushKey('')
    setLivePlayKey('')
  }

  const startEdit = (env: UnifiedConfigEnv) => {
    hydrateFormFromEnv(env)
  }

  useEffect(() => {
    if (isCreating) return
    if (envs.length === 0) {
      resetFormForCreate()
      return
    }
    const current = editingEnvId ? envs.find((e) => e.env_id === editingEnvId) : null
    const target = current || envs.find((e) => e.is_active) || envs[0]
    if (target) hydrateFormFromEnv(target)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [service.environments])

  const filteredEnvs = useMemo(() => {
    const q = envSearch.trim().toLowerCase()
    if (!q) return envs
    return envs.filter((e) =>
      [e.name, e.env_id, e.tag, e.endpoint, e.remark].filter(Boolean).some((v) => String(v).toLowerCase().includes(q))
    )
  }, [envs, envSearch])

  const performSave = async () => {
    setIsSaving(true)
    setBanner(null)
    try {
      const built = buildServiceAuthPayload(authDraft, relevantProfiles)
      const extra: Record<string, any> = {}
      if (isIm) {
        const parsed = parseFloat(delaySec)
        extra.delay_sec = Number.isFinite(parsed) && parsed > 0 ? parsed : 0.05
      }
      if (isLive) {
        extra.live_push_domain = livePushDomain.trim()
        extra.live_play_domain = livePlayDomain.trim()
        if (livePushKey.trim()) extra.live_push_key = livePushKey.trim()
        if (livePlayKey.trim()) extra.live_play_key = livePlayKey.trim()
      }
      const res = await fetch(`/api/config/services/${encodeURIComponent(sid)}/environments`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          env_id: editingEnvId || '',
          name: envName.trim() || envTag,
          tag: envTag.trim() || 'DEV',
          visibility: envVisibility,
          remark: envRemark.trim(),
          endpoint: envEndpoint.trim(),
          region: envRegion.trim(),
          provider_profile_id: built.providerProfileId,
          auth_scheme: built.authScheme,
          auth_config: built.authConfig,
          auth_secrets: Object.keys(built.authSecrets).length > 0 ? built.authSecrets : null,
          extra,
          clone_from_env_id: !editingEnvId ? service.active_env_id : null,
          activate: envActivate,
        }),
      })
      if (!res.ok) throw new Error(await extractApiError(res, '保存环境失败'))
      const savedJson = await res.json().catch(() => ({}))
      const savedEnvId = String(savedJson?.data?.env_id || editingEnvId || '')
      showToast({
        type: 'success',
        message: isCreating
          ? `已新增环境「${envName.trim() || envTag}」`
          : `已更新环境「${envName.trim() || envTag}」`,
      })
      if (isCreating && savedEnvId) {
        setIsCreating(false)
        setEditingEnvId(savedEnvId)
      }
      await onRefresh()
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '保存环境失败' })
    } finally {
      setIsSaving(false)
    }
  }

  const handleSaveClick = () => {
    if (!envName.trim()) {
      setBanner({ type: 'error', message: '环境名称不能为空' })
      return
    }
    const switchingToProd =
      envActivate && isProductionEnvTag(envTag, envName) && (!editingEnvId || editingEnvId !== service.active_env_id)
    if (switchingToProd) {
      setPendingProd({ mode: 'save' })
      return
    }
    void performSave()
  }

  const performActivate = async (envId: string) => {
    try {
      const res = await fetch(
        `/api/config/services/${encodeURIComponent(sid)}/environments/${encodeURIComponent(envId)}/activate`,
        { method: 'POST' }
      )
      if (!res.ok) throw new Error(await extractApiError(res, '切换环境失败'))
      showToast({ type: 'success', message: '已切换当前运行环境' })
      await onRefresh()
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '切换环境失败' })
    }
  }

  const performDelete = async (env: UnifiedConfigEnv) => {
    try {
      const res = await fetch(
        `/api/config/services/${encodeURIComponent(sid)}/environments/${encodeURIComponent(env.env_id)}`,
        { method: 'DELETE' }
      )
      if (!res.ok) throw new Error(await extractApiError(res, '删除环境失败'))
      if (editingEnvId === env.env_id) {
        const nextEnv = envs.find((e) => e.env_id !== env.env_id && e.is_active) || envs.find((e) => e.env_id !== env.env_id)
        if (nextEnv) hydrateFormFromEnv(nextEnv)
        else resetFormForCreate()
      }
      showToast({ type: 'info', message: `已删除环境「${env.name}」` })
      await onRefresh()
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '删除环境失败' })
    }
  }

  return (
    <div className="space-y-4">
      <Card className="border-slate-200/80 dark:border-slate-800">
        <CardHeader className="pb-3 pt-4 px-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle className="text-sm font-bold">运行环境清单 ({envs.length})</CardTitle>
              <CardDescription className="text-xs">
                点击任意环境即可直接查看与修改配置；编辑时留空密钥自动保留原加密凭据
              </CardDescription>
            </div>
            <div className="flex items-center gap-2">
              {envs.length > 3 && (
                <div className="relative flex items-center">
                  <Search className="absolute left-2.5 h-3.5 w-3.5 text-slate-400 pointer-events-none" />
                  <input
                    value={envSearch}
                    onChange={(e) => setEnvSearch(e.target.value)}
                    placeholder="搜索环境..."
                    className="h-7 w-40 pl-8 pr-6 text-xs rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900"
                  />
                  {envSearch && (
                    <button type="button" onClick={() => setEnvSearch('')} className="absolute right-1.5 text-slate-400 cursor-pointer"><X className="h-3 w-3" /></button>
                  )}
                </div>
              )}
              <Button
                type="button"
                size="sm"
                onClick={resetFormForCreate}
                className="h-7 px-2.5 text-xs gap-1 bg-blue-600 hover:bg-blue-700 text-white cursor-pointer"
              >
                <Plus className="h-3.5 w-3.5" />
                <span>新增环境</span>
              </Button>
            </div>
          </div>
        </CardHeader>
        <CardContent className="px-5 pb-4">
          {filteredEnvs.length === 0 ? (
            <div className="py-8 text-center text-xs text-slate-400">
              没有匹配的运行环境
            </div>
          ) : (
            <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 gap-2.5">
              {filteredEnvs.map((env) => {
                const isSelected = !isCreating && editingEnvId === env.env_id
                const summaryParts = buildEnvSummaryParts(env, protoId, isLive)
                const summaryText = summaryParts.join(' · ')
                return (
                  <div
                    key={env.env_id}
                    role="button"
                    tabIndex={0}
                    onClick={() => startEdit(env)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault()
                        startEdit(env)
                      }
                    }}
                    className={`flex flex-col justify-between gap-2.5 rounded-xl border p-3 text-xs transition-all cursor-pointer ${
                      isSelected
                        ? 'border-blue-500 ring-1 ring-blue-400/50 bg-blue-50/50 dark:bg-blue-950/25 shadow-2xs'
                        : env.is_active
                          ? 'border-emerald-300/90 dark:border-emerald-800 bg-emerald-50/25 dark:bg-emerald-950/15 hover:border-blue-300'
                          : 'border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 hover:border-slate-300 dark:hover:border-slate-700'
                    }`}
                  >
                    {/* Tier 1: Tag + Name + Active/Activate status */}
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-1.5 min-w-0 flex-1">
                        <span
                          className={`px-1.5 py-0.2 rounded text-[10px] font-mono font-bold border shrink-0 ${getTagBadgeStyle(env.tag || 'PROD')}`}
                        >
                          {env.tag || 'PROD'}
                        </span>
                        <span
                          title={env.name}
                          className="font-bold text-slate-900 dark:text-slate-100 truncate"
                        >
                          {env.name}
                        </span>
                      </div>
                      <div className="shrink-0">
                        {env.is_active ? (
                          <span className="inline-flex items-center gap-0.5 rounded-full bg-emerald-100/80 dark:bg-emerald-950/70 border border-emerald-200/80 dark:border-emerald-800 px-2 py-0.5 text-[10px] font-semibold text-emerald-700 dark:text-emerald-300">
                            <Check className="h-2.5 w-2.5" />
                            使用中
                          </span>
                        ) : (
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            onClick={(e) => {
                              e.stopPropagation()
                              if (isProductionEnvTag(env.tag, env.name)) setPendingProd({ mode: 'activate', env })
                              else void performActivate(env.env_id)
                            }}
                            className="h-6 px-2 text-[11px] cursor-pointer"
                          >
                            启用
                          </Button>
                        )}
                      </div>
                    </div>

                    {/* Tier 2: Endpoint/parameter summary + credential source */}
                    <div className="space-y-1.5 min-w-0">
                      <div
                        title={summaryText || undefined}
                        className="text-[11px] font-mono text-slate-500 dark:text-slate-400 truncate"
                      >
                        {summaryText || '未配置连接摘要'}
                      </div>
                      <div className="flex items-center gap-1.5 flex-wrap">
                        {env.provider_profile_id ? (
                          (() => {
                            const boundProfile = profileById.get(env.provider_profile_id)
                            if (boundProfile) {
                              return (
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation()
                                    onOpenAccounts(env.provider_profile_id)
                                  }}
                                  title="点击前往共享凭据查看或修改"
                                  className="inline-flex items-center gap-1 max-w-full rounded-md border border-slate-200 dark:border-slate-700 bg-slate-50/80 dark:bg-slate-800/70 px-1.5 py-0.5 text-[10px] font-medium text-slate-600 dark:text-slate-300 hover:border-slate-300 hover:text-slate-900 dark:hover:text-slate-100 cursor-pointer transition-colors"
                                >
                                  <Key className="h-2.5 w-2.5 shrink-0 text-slate-400" />
                                  <span className="truncate">共享凭据 · {boundProfile.name}</span>
                                </button>
                              )
                            }
                            return (
                              <Badge
                                variant="outline"
                                className="text-[10px] max-w-full border-rose-300 text-rose-700 bg-rose-50 dark:border-rose-800 dark:text-rose-300 dark:bg-rose-950/40 inline-flex items-center gap-1"
                              >
                                <AlertTriangle className="h-2.5 w-2.5 shrink-0" />
                                <span className="truncate">共享凭据已失效 ({env.provider_profile_id})</span>
                              </Badge>
                            )
                          })()
                        ) : (
                          <>
                            <Badge variant="outline" className="text-[10px] max-w-full truncate">
                              {AUTH_SCHEME_LABELS[env.auth_scheme] || env.auth_scheme}
                            </Badge>
                            {!env.has_credentials && implicitProviderProfile && (
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation()
                                  onOpenAccounts(implicitProviderProfile.profile_id)
                                }}
                                title="未显式绑定时，默认复用同厂商当前激活的共享凭据"
                                className="inline-flex items-center gap-1 max-w-full rounded-md border border-slate-200 dark:border-slate-700 bg-slate-50/80 dark:bg-slate-800/70 px-1.5 py-0.5 text-[10px] font-medium text-slate-600 dark:text-slate-300 hover:border-slate-300 hover:text-slate-900 dark:hover:text-slate-100 cursor-pointer transition-colors"
                              >
                                <Key className="h-2.5 w-2.5 shrink-0 text-slate-400" />
                                <span className="truncate">默认复用 · {implicitProviderProfile.name}</span>
                              </button>
                            )}
                          </>
                        )}
                      </div>
                    </div>

                    {/* Tier 3: Footer visibility/editing + compact actions */}
                    <div className="flex items-center justify-between gap-2 pt-2 border-t border-slate-100 dark:border-slate-800/80">
                      <div className="flex items-center gap-2 min-w-0">
                        <span className="text-[10px] text-slate-400 shrink-0">
                          {env.visibility === 'personal' ? '仅自己' : '共享'}
                        </span>
                        {isSelected && (
                          <span className="inline-flex items-center text-[10px] font-medium text-blue-600 dark:text-blue-400 truncate">
                            正在编辑
                          </span>
                        )}
                      </div>
                      <div className="flex items-center gap-1 shrink-0">
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={testingEnvId === env.env_id}
                          onClick={(e) => {
                            e.stopPropagation()
                            void onTestEnv(env.env_id)
                          }}
                          className="h-6 px-2 text-[11px] cursor-pointer"
                        >
                          {testingEnvId === env.env_id ? '测试中...' : '测连通'}
                        </Button>
                        {envs.length > 1 && (
                          <Button
                            type="button"
                            size="sm"
                            variant="ghost"
                            aria-label="删除环境"
                            onClick={(e) => {
                              e.stopPropagation()
                              setPendingDelete(env)
                            }}
                            className="h-6 w-6 p-0 text-rose-600 hover:text-rose-700 hover:bg-rose-50 dark:hover:bg-rose-950/40 cursor-pointer"
                          >
                            <Trash2 className="h-3 w-3" />
                          </Button>
                        )}
                      </div>
                    </div>
                  </div>
                )
              })}
            </div>
          )}
        </CardContent>
      </Card>

      <Card className="border-slate-200/80 dark:border-slate-800">
        <CardHeader className="pb-3 pt-4 px-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <CardTitle className="text-sm font-bold flex items-center gap-1.5 flex-wrap">
              {isCreating ? (
                <>
                  <Plus className="h-4 w-4 text-blue-600" />
                  <span>新增运行环境</span>
                </>
              ) : (
                <>
                  <SlidersHorizontal className="h-4 w-4 text-blue-600" />
                  <span>环境配置：{envName || editingEnvId}</span>
                  <span className={`px-1.5 py-0.2 rounded text-[10px] font-mono font-bold border ${getTagBadgeStyle(envTag || 'PROD')}`}>
                    {envTag || 'PROD'}
                  </span>
                  {envs.find((e) => e.env_id === editingEnvId)?.is_active && (
                    <span className="inline-flex items-center gap-0.5 text-[11px] font-semibold text-emerald-700 dark:text-emerald-400">
                      <Check className="h-3 w-3" />使用中
                    </span>
                  )}
                </>
              )}
            </CardTitle>
            {isCreating && envs.length > 0 && (
              <Button
                type="button"
                size="sm"
                variant="ghost"
                onClick={() => {
                  const target = envs.find((e) => e.is_active) || envs[0]
                  if (target) hydrateFormFromEnv(target)
                }}
                className="h-7 text-xs cursor-pointer"
              >
                返回查看环境
              </Button>
            )}
          </div>
          <div className="flex items-center gap-1.5 text-[11px] text-slate-500 mt-1">
            <ShieldCheck className="h-3.5 w-3.5 text-emerald-600 shrink-0" />
            <span>所有密钥均经 AES-256-GCM 加密保存；编辑时留空密钥绝不会覆盖原有真实密钥。</span>
          </div>
        </CardHeader>
        <CardContent className="px-5 pb-5 space-y-3.5">
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
            <div className="space-y-1">
              <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-300">环境名称 *</label>
              <Input value={envName} onChange={(e) => setEnvName(e.target.value)} placeholder="例如: 开发联调环境 / 生产正式环境" className="h-8 text-xs" />
            </div>
            <div className="space-y-1">
              <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-300">环境标签</label>
              <div className="flex items-center gap-1.5 flex-wrap">
                <Input value={envTag} onChange={(e) => setEnvTag(e.target.value.toUpperCase())} placeholder="PROD / DEV" className="h-8 w-24 font-mono text-xs uppercase" />
                {PRESET_TAGS.map((t) => (
                  <button key={t} type="button" onClick={() => setEnvTag(t)} className={`px-2 py-1 rounded text-[10px] font-mono font-bold border cursor-pointer ${envTag === t ? `${getTagBadgeStyle(t)} ring-1 ring-blue-400` : 'bg-slate-50 dark:bg-slate-800 text-slate-500 border-slate-200 dark:border-slate-700'}`}>
                    {t}
                  </button>
                ))}
              </div>
            </div>
          </div>

          <div className="grid grid-cols-1 lg:grid-cols-3 gap-3 items-end">
            <div className="lg:col-span-2 space-y-1">
              <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-300">备注说明</label>
              <Input value={envRemark} onChange={(e) => setEnvRemark(e.target.value)} placeholder="可选：环境用途、负责人或注意事项" className="h-8 text-xs" />
            </div>
            <div className="space-y-1">
              <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-300">可见范围</label>
              <div className="flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 p-0.5 h-8">
                {([{ value: 'tenant', label: '团队共享' }, { value: 'personal', label: '仅自己' }] as const).map((opt) => (
                  <button key={opt.value} type="button" onClick={() => setEnvVisibility(opt.value)} className={`flex-1 h-full rounded text-xs font-medium cursor-pointer ${envVisibility === opt.value ? 'bg-white dark:bg-slate-900 text-blue-700 dark:text-blue-300 shadow-2xs' : 'text-slate-500'}`}>
                    {opt.label}
                  </button>
                ))}
              </div>
            </div>
          </div>

          {/* Endpoint + Region with protocol-driven official presets */}
          <div className="space-y-2 pt-2 border-t border-slate-100 dark:border-slate-800">
            <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-300 flex items-center gap-1">
              <Globe className="h-3.5 w-3.5" />服务地址与地域
            </label>
            {isIm && (
              <div className="space-y-2">
                <div className="grid grid-cols-1 lg:grid-cols-2 gap-2">
                  <select value={envEndpoint} onChange={(e) => setEnvEndpoint(e.target.value)} className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 text-xs font-mono">
                    {OFFICIAL_REGIONS.map((r) => (
                      <optgroup key={r.region} label={r.name}>
                        <option value={r.primary}>{r.name} · 主域名 ({r.primary})</option>
                        <option value={r.backup}>{r.name} · 备域名 ({r.backup})</option>
                      </optgroup>
                    ))}
                  </select>
                  <Input value={envEndpoint} onChange={(e) => setEnvEndpoint(e.target.value)} placeholder="console.tim.qq.com" className="h-8 font-mono text-xs" />
                </div>
                <div className="flex items-center gap-1.5 flex-wrap">
                  {OFFICIAL_REGIONS.map((r) => (
                    <div key={r.region} className="inline-flex rounded border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 p-0.5 text-[10px]">
                      <button type="button" onClick={() => setEnvEndpoint(r.primary)} className={`px-1.5 py-0.5 rounded cursor-pointer ${envEndpoint === r.primary ? 'bg-blue-600 text-white font-semibold' : 'text-slate-600 dark:text-slate-300'}`}>{r.name}</button>
                      <button type="button" onClick={() => setEnvEndpoint(r.backup)} className={`px-1 py-0.5 rounded border-l border-slate-100 dark:border-slate-700 cursor-pointer ${envEndpoint === r.backup ? 'bg-indigo-600 text-white font-semibold' : 'text-slate-400'}`}>备</button>
                    </div>
                  ))}
                </div>
              </div>
            )}
            {isTc3 && (
              <div className="space-y-2">
                {isLive && (
                  <select
                    value={envEndpoint}
                    onChange={(e) => {
                      const ep = e.target.value
                      const hit = OFFICIAL_LIVE_REGIONS.find((r) => r.endpoint === ep)
                      setEnvEndpoint(ep)
                      if (hit) setEnvRegion(hit.region)
                    }}
                    className="w-full h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 text-xs font-mono"
                  >
                    {OFFICIAL_LIVE_REGIONS.map((r) => <option key={r.endpoint} value={r.endpoint}>{r.name}（{r.endpoint}）</option>)}
                  </select>
                )}
                <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                  <Input value={envRegion} onChange={(e) => setEnvRegion(e.target.value)} placeholder="ap-guangzhou" className="h-8 font-mono text-xs" />
                  <Input value={envEndpoint} onChange={(e) => setEnvEndpoint(e.target.value)} placeholder={`${sid}.tencentcloudapi.com`} className="sm:col-span-2 h-8 font-mono text-xs" />
                </div>
              </div>
            )}
            {!isIm && !isTc3 && (
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                <Input value={envEndpoint} onChange={(e) => setEnvEndpoint(e.target.value)} placeholder="https://api.example.com" className="sm:col-span-2 h-8 font-mono text-xs" />
                <Input value={envRegion} onChange={(e) => setEnvRegion(e.target.value)} placeholder="地域 Region（可选）" className="h-8 font-mono text-xs" />
              </div>
            )}
          </div>

          {/* Unified Auth Form for ALL Protocols */}
          <div className="pt-2 border-t border-slate-100 dark:border-slate-800">
            <ServiceAuthFields
              draft={authDraft}
              onChange={setAuthDraft}
              profiles={relevantProfiles}
              mode="custom"
              isEditing={Boolean(editingEnvId)}
              endpoint={envEndpoint}
              serviceId={sid}
              envId={editingEnvId || ''}
              allowedSchemes={allowedSchemesForProtocol(protoId)}
              expectedProvider={expectedProvider}
              onOpenAccounts={onOpenAccounts}
              showToast={showToast}
            />
          </div>

          {/* Minimal Product-Specific Extras */}
          {isIm && (
            <div className="pt-2 border-t border-slate-100 dark:border-slate-800 max-w-xs space-y-1">
              <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-300">批量调用间隔 (秒)</label>
              <Input type="number" step="0.01" value={delaySec} onChange={(e) => setDelaySec(e.target.value)} className="h-8 font-mono text-xs" />
            </div>
          )}
          {isLive && (
            <div className="pt-2 border-t border-slate-100 dark:border-slate-800 space-y-2">
              <label className="text-[11px] font-semibold text-slate-600 dark:text-slate-300">云直播推拉流域名与防盗链 Key（可选）</label>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                <Input value={livePushDomain} onChange={(e) => setLivePushDomain(e.target.value)} placeholder="推流域名 push.yourdomain.com" className="h-8 font-mono text-xs" />
                <Input value={livePlayDomain} onChange={(e) => setLivePlayDomain(e.target.value)} placeholder="播放域名 play.yourdomain.com" className="h-8 font-mono text-xs" />
                <Input
                  type="password"
                  value={livePushKey}
                  onChange={(e) => setLivePushKey(e.target.value)}
                  placeholder={
                    !isCreating && envs.find((e) => e.env_id === editingEnvId)?.extra?.has_live_push_key
                      ? '推流防盗链 Key（已配置，留空保留）'
                      : '推流防盗链 Key'
                  }
                  className="h-8 font-mono text-xs"
                />
                <Input
                  type="password"
                  value={livePlayKey}
                  onChange={(e) => setLivePlayKey(e.target.value)}
                  placeholder={
                    !isCreating && envs.find((e) => e.env_id === editingEnvId)?.extra?.has_live_play_key
                      ? '播放防盗链 Key（已配置，留空保留）'
                      : '播放防盗链 Key'
                  }
                  className="h-8 font-mono text-xs"
                />
              </div>
            </div>
          )}

          <div className="flex flex-wrap items-center justify-between gap-2 pt-2">
            <label className="inline-flex items-center gap-2 text-xs text-slate-600 dark:text-slate-300 cursor-pointer">
              <input type="checkbox" checked={envActivate} onChange={(e) => setEnvActivate(e.target.checked)} className="rounded" />
              <span>保存后立即设为当前激活环境</span>
            </label>
            <Button type="button" size="sm" disabled={isSaving} onClick={handleSaveClick} className="h-8 px-3.5 text-xs bg-blue-600 hover:bg-blue-700 text-white cursor-pointer">
              {isSaving ? '保存中...' : isCreating ? '保存并添加环境' : '保存配置'}
            </Button>
          </div>
        </CardContent>
      </Card>

      {pendingProd && (
        <ConfirmationDialog
          title="确认切换到生产环境"
          description={
            pendingProd.mode === 'activate'
              ? `即将把「${service.name}」切换至生产环境 [${pendingProd.env.tag}] ${pendingProd.env.name}。`
              : `即将保存并激活「${service.name}」的生产环境 [${envTag}] ${envName}。`
          }
          confirmLabel="确认切至生产"
          destructive
          onCancel={() => setPendingProd(null)}
          onConfirm={() => {
            const p = pendingProd
            setPendingProd(null)
            if (p.mode === 'activate') void performActivate(p.env.env_id)
            else void performSave()
          }}
        />
      )}
      {pendingDelete && (
        <ConfirmationDialog
          title={`删除环境「${pendingDelete.name}」？`}
          description="删除后该环境的地址与加密凭据将无法恢复，请确认。"
          confirmLabel="确认删除"
          destructive
          onCancel={() => setPendingDelete(null)}
          onConfirm={() => {
            const target = pendingDelete
            setPendingDelete(null)
            void performDelete(target)
          }}
        />
      )}
    </div>
  )
}
