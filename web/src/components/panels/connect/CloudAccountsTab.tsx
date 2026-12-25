import React, { useEffect, useMemo, useState } from 'react'
import {
  Activity,
  AlertCircle,
  ArrowLeft,
  Check,
  CheckCircle2,
  Eye,
  EyeOff,
  Key,
  Link2,
  Loader2,
  Plus,
  RefreshCw,
  Search,
  ShieldCheck,
  Trash2,
  X,
} from 'lucide-react'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { getTagBadgeStyle } from '@/components/common/Header'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import type { CloudService, UnifiedProviderProfile, UnifiedServiceEnvironment } from '@/stores/apiStore'
import { buildProviderProfilePayload, defaultRegionForProvider } from './authDraft'
import { PRESET_TAGS, PROVIDER_LABELS, type CloudProviderChoice } from './types'

const PROVIDER_FILTER_OPTIONS: ReadonlyArray<{ value: 'all' | CloudProviderChoice; label: string }> = [
  { value: 'all', label: '全部厂商' },
  { value: 'alibaba_cloud', label: '阿里云' },
  { value: 'tencent_cloud', label: '腾讯云' },
  { value: 'aws', label: 'AWS' },
  { value: 'gcp', label: 'GCP' },
  { value: 'azure', label: 'Azure' },
]

interface LinkedEnvRef {
  service_id: string
  service_label: string
  env_id: string
  env_name: string
  env_tag: string
  implicit: boolean
}

interface CloudAccountsTabProps {
  profiles: UnifiedProviderProfile[]
  serviceEnvs?: UnifiedServiceEnvironment[]
  services?: CloudService[]
  focusProfileId?: string
  onClearFocusProfile?: () => void
  onRefreshProfiles: () => Promise<void>
  isRefreshing?: boolean
  onOpenService?: (serviceId: string) => void
  feedback?: { type: 'success' | 'error'; message: string } | null
  setFeedback: (fb: { type: 'success' | 'error'; message: string } | null) => void
  showToast: (t: { type: 'success' | 'info' | 'warning' | 'error'; message: string }) => void
}

function normalizeProvider(raw?: string): CloudProviderChoice {
  if (raw === 'tencent_cloud' || raw === 'aws' || raw === 'gcp' || raw === 'azure') {
    return raw
  }
  return 'alibaba_cloud'
}

export const CloudAccountsTab: React.FC<CloudAccountsTabProps> = ({
  profiles,
  serviceEnvs = [],
  services = [],
  focusProfileId,
  onClearFocusProfile,
  onRefreshProfiles,
  isRefreshing = false,
  onOpenService,
  feedback = null,
  setFeedback,
  showToast,
}) => {
  const [searchQuery, setSearchQuery] = useState('')
  const [providerFilter, setProviderFilter] = useState<'all' | CloudProviderChoice>('all')
  const [isCreating, setIsCreating] = useState(false)
  const [selectedProfileId, setSelectedProfileId] = useState<string>('')
  const [pendingDeleteProfile, setPendingDeleteProfile] = useState<UnifiedProviderProfile | null>(null)
  const [isDeletingProfile, setIsDeletingProfile] = useState(false)

  const [profileProvider, setProfileProvider] = useState<CloudProviderChoice>('alibaba_cloud')
  const [profileName, setProfileName] = useState('')
  const [profileTag, setProfileTag] = useState('PROD')
  const [profileRegion, setProfileRegion] = useState('cn-hangzhou')
  const [profileEndpoint, setProfileEndpoint] = useState('')
  const [accessKeyId, setAccessKeyId] = useState('')
  const [accessKeySecret, setAccessKeySecret] = useState('')
  const [securityToken, setSecurityToken] = useState('')
  const [awsServiceName, setAwsServiceName] = useState('sts')
  const [gcpSaJsonPaste, setGcpSaJsonPaste] = useState('')
  const [gcpClientEmail, setGcpClientEmail] = useState('')
  const [gcpPrivateKey, setGcpPrivateKey] = useState('')
  const [gcpScope, setGcpScope] = useState('https://www.googleapis.com/auth/cloud-platform')
  const [gcpProjectId, setGcpProjectId] = useState('')
  const [azureTenantId, setAzureTenantId] = useState('')
  const [azureClientId, setAzureClientId] = useState('')
  const [azureClientSecret, setAzureClientSecret] = useState('')
  const [azureScope, setAzureScope] = useState('https://management.azure.com/.default')
  const [azureSubscriptionId, setAzureSubscriptionId] = useState('')
  const [azureApiVersion, setAzureApiVersion] = useState('2024-01-01')
  const [showSecret, setShowSecret] = useState(false)
  const [isSavingProfile, setIsSavingProfile] = useState(false)
  const [testingProfileId, setTestingProfileId] = useState('')
  const [testResults, setTestResults] = useState<
    Record<
      string,
      {
        ok: boolean
        cost_ms?: number
        identity?: Record<string, any>
        error_message?: string
      }
    >
  >({})

  const hydrateFromProfile = (profile: UnifiedProviderProfile) => {
    const provider = normalizeProvider(profile.provider)
    setIsCreating(false)
    setSelectedProfileId(profile.profile_id)
    setProfileProvider(provider)
    setProfileName(profile.name || '')
    setProfileTag(profile.tag || 'PROD')
    setProfileRegion(profile.region || '')
    setProfileEndpoint(profile.endpoint || '')
    setAccessKeyId(String(profile.auth_config?.access_key_id || profile.auth_config?.secret_id || ''))
    setAccessKeySecret('')
    setSecurityToken('')
    setAwsServiceName(String(profile.auth_config?.service || 'sts'))
    setGcpSaJsonPaste('')
    setGcpClientEmail(String(profile.auth_config?.client_email || ''))
    setGcpPrivateKey('')
    setGcpScope(String(profile.auth_config?.scope || 'https://www.googleapis.com/auth/cloud-platform'))
    const defParams = (profile as any).extra?.default_params || {}
    setGcpProjectId(String(defParams.projectId || ''))
    setAzureTenantId(String(profile.auth_config?.tenant_id || ''))
    setAzureClientId('')
    setAzureClientSecret('')
    setAzureScope(String(profile.auth_config?.scope || 'https://management.azure.com/.default'))
    setAzureSubscriptionId(String(defParams.subscriptionId || ''))
    setAzureApiVersion(String(defParams['api-version'] || '2024-01-01'))
  }

  const startCreate = (nextProvider: CloudProviderChoice = 'alibaba_cloud') => {
    setIsCreating(true)
    setSelectedProfileId('')
    setProfileProvider(nextProvider)
    setProfileName('')
    setProfileTag('PROD')
    setProfileRegion(defaultRegionForProvider(nextProvider))
    setProfileEndpoint('')
    setAccessKeyId('')
    setAccessKeySecret('')
    setSecurityToken('')
    setAwsServiceName('sts')
    setGcpSaJsonPaste('')
    setGcpClientEmail('')
    setGcpPrivateKey('')
    setGcpScope('https://www.googleapis.com/auth/cloud-platform')
    setGcpProjectId('')
    setAzureTenantId('')
    setAzureClientId('')
    setAzureClientSecret('')
    setAzureScope('https://management.azure.com/.default')
    setAzureSubscriptionId('')
    setAzureApiVersion('2024-01-01')
    setFeedback(null)
  }

  // Single selection effect: honor deep-link focusProfileId first, else auto-select active/first
  useEffect(() => {
    if (focusProfileId) {
      const target = profiles.find((p) => p.profile_id === focusProfileId)
      if (target) {
        hydrateFromProfile(target)
        setProviderFilter('all')
        setSearchQuery('')
        onClearFocusProfile?.()
        return
      }
      if (profiles.length > 0) {
        onClearFocusProfile?.()
      } else {
        return
      }
    }
    if (isCreating) return
    if (profiles.length === 0) {
      startCreate('alibaba_cloud')
      return
    }
    const existing = selectedProfileId ? profiles.find((p) => p.profile_id === selectedProfileId) : null
    if (existing) return
    const fallback = profiles.find((p) => p.is_active) || profiles[0]
    if (fallback) hydrateFromProfile(fallback)
  }, [focusProfileId, profiles, selectedProfileId, isCreating])

  const selectedProfile = useMemo(
    () => (!isCreating ? profiles.find((p) => p.profile_id === selectedProfileId) || null : null),
    [isCreating, profiles, selectedProfileId]
  )

  const linkedRefsByProfileId = useMemo(() => {
    const serviceById = new Map(services.map((s) => [s.id.toLowerCase(), s]))
    const result = new Map<string, LinkedEnvRef[]>()
    for (const p of profiles) {
      const refs: LinkedEnvRef[] = []
      const seen = new Set<string>()
      for (const env of serviceEnvs) {
        const sid = (env.service_id || '').toLowerCase()
        const key = `${sid}::${env.env_id}`
        const svc = serviceById.get(sid)
        const svcLabel = svc?.shortName || svc?.name || env.service_id
        if (env.provider_profile_id === p.profile_id) {
          if (!seen.has(key)) {
            seen.add(key)
            refs.push({
              service_id: env.service_id,
              service_label: svcLabel,
              env_id: env.env_id,
              env_name: env.name || env.env_id,
              env_tag: env.tag || 'PROD',
              implicit: false,
            })
          }
        } else if (
          p.is_active &&
          !env.provider_profile_id &&
          !env.has_credentials &&
          (env.protocol_id === 'tc_api3' || env.protocol_id === 'aliyun_acs3')
        ) {
          const envProvider =
            svc?.provider || (env.protocol_id === 'tc_api3' ? 'tencent_cloud' : 'alibaba_cloud')
          if (envProvider === p.provider && !seen.has(key)) {
            seen.add(key)
            refs.push({
              service_id: env.service_id,
              service_label: svcLabel,
              env_id: env.env_id,
              env_name: env.name || env.env_id,
              env_tag: env.tag || 'PROD',
              implicit: true,
            })
          }
        }
      }
      result.set(p.profile_id, refs)
    }
    return result
  }, [profiles, serviceEnvs, services])

  const filteredProfiles = useMemo(() => {
    const q = searchQuery.trim().toLowerCase()
    return profiles.filter((p) => {
      if (providerFilter !== 'all' && p.provider !== providerFilter) return false
      if (!q) return true
      const refs = linkedRefsByProfileId.get(p.profile_id) || []
      return [
        p.name,
        p.profile_id,
        p.region,
        p.tag,
        PROVIDER_LABELS[p.provider] || p.provider,
        p.auth_config?.access_key_id,
        p.auth_config?.secret_id,
        p.auth_config?.client_email,
        p.auth_config?.tenant_id,
        ...refs.map((r) => `${r.service_label} ${r.env_name}`),
      ]
        .filter(Boolean)
        .some((v) => String(v).toLowerCase().includes(q))
    })
  }, [profiles, providerFilter, searchQuery, linkedRefsByProfileId])

  const handleParseGcpSaJson = (raw: string) => {
    setGcpSaJsonPaste(raw)
    try {
      const parsed = JSON.parse(raw)
      if (parsed && typeof parsed === 'object') {
        if (parsed.client_email) setGcpClientEmail(String(parsed.client_email))
        if (parsed.private_key) setGcpPrivateKey(String(parsed.private_key))
        if (parsed.project_id) {
          setGcpProjectId(String(parsed.project_id))
          if (!profileName.trim()) setProfileName(`GCP ${parsed.project_id}`)
        }
      }
    } catch {}
  }

  const handleSaveProfile = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!profileName.trim()) {
      setFeedback({ type: 'error', message: '请填写凭据名称（例如：阿里云生产凭据）' })
      return
    }
    setIsSavingProfile(true)
    setFeedback(null)
    try {
      const editingId = isCreating ? '' : selectedProfileId
      const payload = buildProviderProfilePayload({
        editingProfileId: editingId,
        provider: profileProvider,
        name: profileName,
        tag: profileTag,
        region: profileRegion,
        endpoint: profileEndpoint,
        accessKeyId,
        accessKeySecret,
        securityToken,
        awsServiceName,
        gcpClientEmail,
        gcpPrivateKey,
        gcpScope,
        gcpProjectId,
        azureTenantId,
        azureClientId,
        azureClientSecret,
        azureScope,
        azureSubscriptionId,
        azureApiVersion,
      })
      const res = await fetch('/api/protocols/provider-profiles', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      const json = await res.json().catch(() => ({}))
      if (!res.ok || json.status !== 'success') {
        throw new Error(json.detail || '保存凭据失败')
      }
      const savedData = json.data as UnifiedProviderProfile | undefined
      setFeedback({
        type: 'success',
        message: editingId ? `已更新共享凭据「${profileName.trim()}」` : `已新增共享凭据「${profileName.trim()}」`,
      })
      showToast({ type: 'success', message: editingId ? '共享凭据已更新' : '共享凭据已保存' })
      if (savedData?.profile_id) {
        hydrateFromProfile(savedData)
      }
      await onRefreshProfiles()
    } catch (err: any) {
      setFeedback({ type: 'error', message: err?.message || '保存凭据失败' })
    } finally {
      setIsSavingProfile(false)
    }
  }

  const handleActivateProfile = async (profileId: string) => {
    setFeedback(null)
    try {
      const res = await fetch(`/api/protocols/provider-profiles/${encodeURIComponent(profileId)}/activate`, {
        method: 'POST',
      })
      const json = await res.json().catch(() => ({}))
      if (!res.ok || json.status !== 'success') throw new Error(json.detail || '切换失败')
      showToast({ type: 'success', message: '已设为该厂商默认共享凭据' })
      await onRefreshProfiles()
    } catch (err: any) {
      setFeedback({ type: 'error', message: err?.message || '切换失败' })
    }
  }

  const handleDeleteProfile = async (profileId: string) => {
    setIsDeletingProfile(true)
    setFeedback(null)
    try {
      const res = await fetch(`/api/protocols/provider-profiles/${encodeURIComponent(profileId)}`, {
        method: 'DELETE',
      })
      const json = await res.json().catch(() => ({}))
      if (!res.ok || json.status !== 'success') throw new Error(json.detail || '删除失败')
      setTestResults((prev) => {
        const next = { ...prev }
        delete next[profileId]
        return next
      })
      setPendingDeleteProfile(null)
      if (selectedProfileId === profileId) {
        setSelectedProfileId('')
      }
      showToast({ type: 'info', message: '已删除共享凭据' })
      await onRefreshProfiles()
    } catch (err: any) {
      setFeedback({ type: 'error', message: err?.message || '删除失败' })
    } finally {
      setIsDeletingProfile(false)
    }
  }

  const handleTestProfile = async (profileId: string) => {
    setTestingProfileId(profileId)
    try {
      const res = await fetch(`/api/protocols/provider-profiles/${encodeURIComponent(profileId)}/test`, {
        method: 'POST',
      })
      const json = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(json.detail || '测试凭据失败')
      const data = json.data || {}
      const ok = Boolean(data.ok)
      setTestResults((prev) => ({
        ...prev,
        [profileId]: {
          ok,
          cost_ms: data.cost_ms,
          identity: data.identity || {},
          error_message: data.error_message || '',
        },
      }))
      showToast({
        type: ok ? 'success' : 'error',
        message: ok ? `凭据连通验证通过 (${data.cost_ms || 0}ms)` : data.error_message || '凭据验证失败',
      })
    } catch (err: any) {
      const msg = err?.message || '测试凭据失败'
      setTestResults((prev) => ({ ...prev, [profileId]: { ok: false, error_message: msg } }))
      showToast({ type: 'error', message: msg })
    } finally {
      setTestingProfileId('')
    }
  }

  const selectedRefs = selectedProfile ? linkedRefsByProfileId.get(selectedProfile.profile_id) || [] : []
  const selectedTest = selectedProfile ? testResults[selectedProfile.profile_id] : undefined

  return (
    <div className="flex h-full flex-col md:flex-row overflow-hidden">
      {/* Left sidebar — matches UnifiedServicesManager */}
      <aside className="w-full md:w-64 lg:w-68 xl:w-72 border-b md:border-b-0 md:border-r border-slate-200/80 dark:border-slate-800 bg-white/80 dark:bg-slate-900/80 flex flex-col shrink-0 max-h-60 md:max-h-none">
        <div className="p-3 border-b border-slate-100 dark:border-slate-800 space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5">
              <span className="text-xs font-bold text-slate-800 dark:text-slate-200">凭据清单</span>
              <span className="text-[10px] font-mono bg-slate-100 dark:bg-slate-800 text-slate-500 px-1.5 py-0.5 rounded-full font-semibold">
                {profiles.length}
              </span>
            </div>
            <div className="flex items-center gap-1">
              <Button
                type="button"
                size="sm"
                variant="ghost"
                onClick={() => void onRefreshProfiles()}
                disabled={isRefreshing}
                title="刷新凭据列表"
                className="h-7 w-7 p-0 cursor-pointer"
              >
                <RefreshCw className={`h-3.5 w-3.5 ${isRefreshing ? 'animate-spin' : ''}`} />
              </Button>
              <Button
                type="button"
                size="sm"
                onClick={() => startCreate(providerFilter === 'all' ? 'alibaba_cloud' : providerFilter)}
                className="h-7 px-2.5 text-[11px] gap-1 bg-blue-600 hover:bg-blue-700 text-white cursor-pointer"
              >
                <Plus className="h-3 w-3" />
                <span>新增凭据</span>
              </Button>
            </div>
          </div>

          <div className="flex items-center gap-1.5">
            <div className="relative flex-1 min-w-0 flex items-center">
              <Search className="absolute left-2.5 h-3.5 w-3.5 text-slate-400 pointer-events-none" />
              <input
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="搜索凭据 / 地域 / 关联..."
                className="w-full h-7 pl-8 pr-6 text-xs rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-850"
              />
              {searchQuery && (
                <button
                  type="button"
                  onClick={() => setSearchQuery('')}
                  className="absolute right-1.5 text-slate-400 cursor-pointer"
                >
                  <X className="h-3 w-3" />
                </button>
              )}
            </div>
            <select
              aria-label="筛选云厂商"
              value={providerFilter}
              onChange={(e) => setProviderFilter(e.target.value as 'all' | CloudProviderChoice)}
              className="h-7 max-w-[96px] shrink-0 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-850 px-1.5 text-[11px] cursor-pointer"
            >
              {PROVIDER_FILTER_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>
        </div>

        <div className="flex-1 overflow-y-auto p-2 space-y-1">
          {filteredProfiles.length === 0 ? (
            <div className="px-3 py-6 text-center text-[11px] text-slate-400">
              {profiles.length === 0
                ? '暂无共享凭据，点击上方「+ 新增凭据」添加'
                : '没有匹配的共享凭据'}
            </div>
          ) : (
            filteredProfiles.map((p) => {
              const selected = !isCreating && p.profile_id === selectedProfileId
              const refs = linkedRefsByProfileId.get(p.profile_id) || []
              return (
                <button
                  key={p.profile_id}
                  type="button"
                  onClick={() => {
                    setFeedback(null)
                    hydrateFromProfile(p)
                  }}
                  className={`w-full text-left rounded-xl px-3 py-2.5 transition-all cursor-pointer border ${
                    selected
                      ? 'bg-blue-50/80 dark:bg-blue-950/40 border-blue-200 dark:border-blue-800 shadow-2xs'
                      : 'bg-transparent border-transparent hover:bg-slate-100/80 dark:hover:bg-slate-800/60'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2 min-w-0">
                      <Key className={`h-3.5 w-3.5 shrink-0 ${selected ? 'text-blue-600 dark:text-blue-400' : 'text-slate-400'}`} />
                      <span
                        className={`text-xs truncate ${
                          selected
                            ? 'font-bold text-blue-900 dark:text-blue-100'
                            : 'font-medium text-slate-700 dark:text-slate-200'
                        }`}
                      >
                        {p.name}
                      </span>
                    </div>
                    <span className={`px-1 py-0.2 rounded text-[9px] font-mono font-bold border shrink-0 ${getTagBadgeStyle(p.tag || 'PROD')}`}>
                      {p.tag || 'PROD'}
                    </span>
                  </div>
                  <div className="flex items-center justify-between gap-2 mt-1 pl-5 text-[10px] text-slate-400">
                    <span className="truncate">
                      {PROVIDER_LABELS[p.provider] || p.provider}
                      {p.region ? ` · ${p.region}` : ''}
                      {p.is_active ? ' · 默认' : ''}
                    </span>
                    <span className="font-mono shrink-0">{refs.length} 关联</span>
                  </div>
                </button>
              )
            })
          )}
        </div>
      </aside>

      {/* Right detail workspace — matches UnifiedServiceDetail */}
      <main className="flex-1 min-w-0 overflow-y-auto bg-slate-50/50 dark:bg-slate-950 p-4 sm:p-6">
        <div className="mx-auto max-w-6xl space-y-4">
          {feedback && (
            <div
              className={`flex items-center justify-between gap-2 rounded-xl border px-4 py-2.5 text-xs font-medium ${
                feedback.type === 'success'
                  ? 'bg-emerald-50 dark:bg-emerald-950/40 text-emerald-800 dark:text-emerald-300 border-emerald-200 dark:border-emerald-800'
                  : 'bg-rose-50 dark:bg-rose-950/40 text-rose-800 dark:text-rose-300 border-rose-200 dark:border-rose-800'
              }`}
            >
              <div className="flex items-center gap-2 min-w-0">
                {feedback.type === 'success' ? (
                  <CheckCircle2 className="h-4 w-4 shrink-0" />
                ) : (
                  <AlertCircle className="h-4 w-4 shrink-0" />
                )}
                <span>{feedback.message}</span>
              </div>
              <button type="button" onClick={() => setFeedback(null)} className="cursor-pointer opacity-70 hover:opacity-100">
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          )}

          {isCreating ? (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 shadow-2xs">
              <div>
                <h2 className="text-base font-bold text-slate-900 dark:text-slate-100">新增共享凭据</h2>
                <p className="text-xs text-slate-500 mt-0.5">
                  配置云厂商主账号密钥（AES-256-GCM 加密），保存后可供同厂商多个服务环境复用。
                </p>
              </div>
              {profiles.length > 0 && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => {
                    const fallback = profiles.find((p) => p.is_active) || profiles[0]
                    if (fallback) hydrateFromProfile(fallback)
                  }}
                  className="h-8 text-xs gap-1 cursor-pointer"
                >
                  <ArrowLeft className="h-3.5 w-3.5" />
                  <span>返回凭据详情</span>
                </Button>
              )}
            </div>
          ) : selectedProfile ? (
            <>
              <div className="flex flex-wrap items-start justify-between gap-3 rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 shadow-2xs">
                <div className="space-y-1 min-w-0">
                  <div className="flex items-center gap-2 flex-wrap">
                    <h2 className="text-base font-bold text-slate-900 dark:text-slate-100">
                      {selectedProfile.name}
                    </h2>
                    <Badge variant="outline" className="text-[10px]">
                      {PROVIDER_LABELS[selectedProfile.provider] || selectedProfile.provider}
                    </Badge>
                    <span className={`px-1.5 py-0.5 rounded text-[10px] font-mono font-bold border ${getTagBadgeStyle(selectedProfile.tag || 'PROD')}`}>
                      {selectedProfile.tag || 'PROD'}
                    </span>
                    {selectedProfile.is_active && (
                      <span className="inline-flex items-center gap-0.5 text-[11px] font-medium text-emerald-700 dark:text-emerald-400">
                        <Check className="h-3.5 w-3.5" />
                        厂商默认
                      </span>
                    )}
                  </div>
                  <p className="text-[11px] font-mono text-slate-500 truncate">
                    {selectedProfile.profile_id} · 地域 {selectedProfile.region || '默认'} ·{' '}
                    {selectedProfile.has_credentials ? '密钥已加密保存' : '尚未填写密钥'}
                  </p>
                </div>

                <div className="flex items-center gap-2 shrink-0 flex-wrap">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={testingProfileId === selectedProfile.profile_id}
                    onClick={() => void handleTestProfile(selectedProfile.profile_id)}
                    className="h-8 gap-1.5 text-xs cursor-pointer"
                  >
                    {testingProfileId === selectedProfile.profile_id ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    ) : (
                      <Activity className="h-3.5 w-3.5" />
                    )}
                    <span>测试凭据</span>
                  </Button>
                  {!selectedProfile.is_active && (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={() => void handleActivateProfile(selectedProfile.profile_id)}
                      className="h-8 text-xs cursor-pointer"
                    >
                      设为默认
                    </Button>
                  )}
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => setPendingDeleteProfile(selectedProfile)}
                    className="h-8 gap-1 text-xs text-rose-600 border-rose-200 dark:border-rose-900/60 hover:bg-rose-50 dark:hover:bg-rose-950/40 cursor-pointer"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                    <span>删除</span>
                  </Button>
                </div>
              </div>

              {selectedTest && (
                <div
                  className={`rounded-xl px-4 py-2.5 text-xs border ${
                    selectedTest.ok
                      ? 'bg-emerald-50/80 dark:bg-emerald-950/30 border-emerald-200 dark:border-emerald-800 text-emerald-800 dark:text-emerald-300'
                      : 'bg-rose-50/80 dark:bg-rose-950/30 border-rose-200 dark:border-rose-800 text-rose-800 dark:text-rose-300'
                  }`}
                >
                  {selectedTest.ok ? (
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                      <span className="font-semibold">
                        验证通过{selectedTest.cost_ms ? `（${selectedTest.cost_ms}ms）` : ''}
                      </span>
                      {(selectedTest.identity?.AccountId ||
                        selectedTest.identity?.Account ||
                        selectedTest.identity?.client_email ||
                        selectedTest.identity?.tenant_id) && (
                        <span className="font-mono text-[11px] opacity-90">
                          身份：
                          {String(
                            selectedTest.identity?.AccountId ||
                              selectedTest.identity?.Account ||
                              selectedTest.identity?.client_email ||
                              selectedTest.identity?.tenant_id
                          )}
                        </span>
                      )}
                    </div>
                  ) : (
                    <span>验证失败：{selectedTest.error_message || '鉴权或网络异常'}</span>
                  )}
                </div>
              )}
            </>
          ) : null}

          <Card className="border-slate-200/80 dark:border-slate-800">
            <CardHeader className="pb-3 pt-4 px-5">
              <CardTitle className="text-sm font-bold flex items-center gap-2">
                <ShieldCheck className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />
                <span>{isCreating ? '凭据信息' : '凭据配置'}</span>
              </CardTitle>
              <CardDescription className="text-xs mt-1">
                所有密钥均经 AES-256-GCM 加密保存；修改时留空密钥自动保留原有真实密钥。
              </CardDescription>
            </CardHeader>
            <CardContent className="px-5 pb-5">
              <form onSubmit={handleSaveProfile} className="space-y-3.5">
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <div>
                    <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">
                      云厂商
                    </label>
                    <select
                      value={profileProvider}
                      disabled={!isCreating}
                      onChange={(e) => {
                        const next = e.target.value as CloudProviderChoice
                        setProfileProvider(next)
                        setProfileRegion(defaultRegionForProvider(next))
                      }}
                      className="w-full h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 disabled:opacity-60 px-2.5 text-xs"
                    >
                      <option value="alibaba_cloud">阿里云 (ACS3)</option>
                      <option value="tencent_cloud">腾讯云 (TC3)</option>
                      <option value="aws">AWS (SigV4)</option>
                      <option value="gcp">GCP (Service Account)</option>
                      <option value="azure">Azure (Entra ID / OAuth2)</option>
                    </select>
                  </div>
                  <div>
                    <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">
                      环境标签
                    </label>
                    <div className="flex items-center gap-1 flex-wrap">
                      {PRESET_TAGS.map((tag) => (
                        <button
                          key={tag}
                          type="button"
                          onClick={() => setProfileTag(tag)}
                          className={`px-2 py-1 rounded text-[10px] font-mono font-bold border cursor-pointer ${
                            profileTag === tag
                              ? `${getTagBadgeStyle(tag)} ring-1 ring-blue-400`
                              : 'bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300 border-slate-200 dark:border-slate-700'
                          }`}
                        >
                          {tag}
                        </button>
                      ))}
                    </div>
                  </div>
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <div>
                    <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">
                      凭据名称
                    </label>
                    <Input
                      value={profileName}
                      onChange={(e) => setProfileName(e.target.value)}
                      placeholder="如：AWS 生产凭据 / Azure 主订阅"
                      className="h-8 text-xs"
                    />
                  </div>
                  <div>
                    <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">
                      默认地域 (Region)
                    </label>
                    <Input
                      value={profileRegion}
                      onChange={(e) => setProfileRegion(e.target.value)}
                      className="h-8 text-xs font-mono"
                    />
                  </div>
                </div>

                {profileProvider === 'gcp' ? (
                  <div className="space-y-2 rounded-xl bg-slate-50 dark:bg-slate-950/60 p-3 border border-slate-200/80 dark:border-slate-800">
                    <div>
                      <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">
                        粘贴 GCP Service Account JSON（自动提取邮箱、私钥与 Project ID）
                      </label>
                      <textarea
                        value={gcpSaJsonPaste}
                        onChange={(e) => handleParseGcpSaJson(e.target.value)}
                        rows={2}
                        placeholder='{"type":"service_account","project_id":"...","private_key":"-----BEGIN PRIVATE KEY-----...","client_email":"..."}'
                        className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-2 text-xs font-mono"
                      />
                    </div>
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                      <Input value={gcpClientEmail} onChange={(e) => setGcpClientEmail(e.target.value)} placeholder="client_email" className="h-8 text-xs font-mono" />
                      <Input value={gcpProjectId} onChange={(e) => setGcpProjectId(e.target.value)} placeholder="默认 projectId（可选）" className="h-8 text-xs font-mono" />
                      <Input type="password" value={gcpPrivateKey} onChange={(e) => setGcpPrivateKey(e.target.value)} placeholder={isCreating ? 'RSA 私钥 PEM' : '留空保留原私钥'} className="h-8 text-xs font-mono" />
                      <Input value={gcpScope} onChange={(e) => setGcpScope(e.target.value)} placeholder="OAuth Scope" className="h-8 text-xs font-mono" />
                    </div>
                  </div>
                ) : profileProvider === 'azure' ? (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 rounded-xl bg-slate-50 dark:bg-slate-950/60 p-3 border border-slate-200/80 dark:border-slate-800">
                    <Input value={azureTenantId} onChange={(e) => setAzureTenantId(e.target.value)} placeholder="Tenant ID (Entra ID 目录 ID)" className="h-8 text-xs font-mono" />
                    <Input value={azureClientId} onChange={(e) => setAzureClientId(e.target.value)} placeholder={isCreating ? 'Client ID (应用程序 ID)' : 'Client ID（留空保留）'} className="h-8 text-xs font-mono" />
                    <Input type="password" value={azureClientSecret} onChange={(e) => setAzureClientSecret(e.target.value)} placeholder={isCreating ? 'Client Secret' : '留空保留原密钥'} className="h-8 text-xs font-mono" />
                    <Input value={azureScope} onChange={(e) => setAzureScope(e.target.value)} placeholder="Scope" className="h-8 text-xs font-mono" />
                    <Input value={azureSubscriptionId} onChange={(e) => setAzureSubscriptionId(e.target.value)} placeholder="默认 subscriptionId（可选）" className="h-8 text-xs font-mono" />
                    <Input value={azureApiVersion} onChange={(e) => setAzureApiVersion(e.target.value)} placeholder="默认 api-version（如 2024-01-01）" className="h-8 text-xs font-mono" />
                  </div>
                ) : (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <div>
                      <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">
                        {profileProvider === 'tencent_cloud' ? 'SecretId' : 'AccessKey ID'}
                      </label>
                      <Input
                        value={accessKeyId}
                        onChange={(e) => setAccessKeyId(e.target.value)}
                        placeholder="LTAI... / AKID... / AKIA..."
                        className="h-8 text-xs font-mono"
                      />
                    </div>
                    <div>
                      <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">
                        {profileProvider === 'tencent_cloud' ? 'SecretKey' : 'AccessKey Secret'}
                      </label>
                      <div className="relative">
                        <Input
                          type={showSecret ? 'text' : 'password'}
                          value={accessKeySecret}
                          onChange={(e) => setAccessKeySecret(e.target.value)}
                          placeholder={isCreating ? '输入密钥...' : '留空保留原密钥'}
                          className="h-8 pr-8 text-xs font-mono"
                        />
                        <button
                          type="button"
                          onClick={() => setShowSecret(!showSecret)}
                          className="absolute right-2 top-2 text-slate-400 cursor-pointer"
                        >
                          {showSecret ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                        </button>
                      </div>
                    </div>
                    {profileProvider === 'aws' && (
                      <div className="sm:col-span-2">
                        <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">
                          AWS 默认签名服务名 (Service，如 sts / ec2 / s3)
                        </label>
                        <Input
                          value={awsServiceName}
                          onChange={(e) => setAwsServiceName(e.target.value)}
                          placeholder="sts"
                          className="h-8 text-xs font-mono"
                        />
                      </div>
                    )}
                  </div>
                )}

                <details className="text-xs text-slate-500">
                  <summary className="cursor-pointer font-medium hover:text-slate-800 dark:hover:text-slate-200">
                    高级可选项（临时 STS Token / 自定义端点）
                  </summary>
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5 mt-2">
                    <Input
                      type={showSecret ? 'text' : 'password'}
                      value={securityToken}
                      onChange={(e) => setSecurityToken(e.target.value)}
                      placeholder="临时 Security Token（非必填）"
                      className="h-8 text-xs font-mono"
                    />
                    <Input
                      value={profileEndpoint}
                      onChange={(e) => setProfileEndpoint(e.target.value)}
                      placeholder="自定义 Endpoint 域名（非必填）"
                      className="h-8 text-xs font-mono"
                    />
                  </div>
                </details>

                <div className="flex items-center justify-end pt-1">
                  <Button
                    type="submit"
                    size="sm"
                    disabled={isSavingProfile}
                    className="h-8 px-3.5 text-xs bg-blue-600 hover:bg-blue-700 text-white cursor-pointer"
                  >
                    {isSavingProfile ? '保存中...' : isCreating ? '保存并添加凭据' : '保存配置'}
                  </Button>
                </div>
              </form>
            </CardContent>
          </Card>

          {!isCreating && selectedProfile && (
            <Card className="border-slate-200/80 dark:border-slate-800">
              <CardHeader className="pb-2.5 pt-4 px-5">
                <CardTitle className="text-sm font-bold flex items-center gap-2">
                  <Link2 className="h-4 w-4 text-slate-500" />
                  <span>关联服务环境 ({selectedRefs.length})</span>
                </CardTitle>
                <CardDescription className="text-xs">
                  修改或轮换此凭据密钥后，下列服务环境自动生效。
                </CardDescription>
              </CardHeader>
              <CardContent className="px-5 pb-4">
                {selectedRefs.length === 0 ? (
                  <p className="text-xs text-slate-400">暂未被任何服务环境引用</p>
                ) : (
                  <div className="flex flex-wrap gap-2">
                    {selectedRefs.map((ref) => (
                      <button
                        key={`${ref.service_id}::${ref.env_id}`}
                        type="button"
                        onClick={() => onOpenService?.(ref.service_id)}
                        title={`前往「服务配置」查看 ${ref.service_label}`}
                        className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50/70 dark:bg-slate-800/70 px-2.5 py-1.5 text-xs text-slate-700 dark:text-slate-200 hover:border-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer transition-colors"
                      >
                        <span className="font-medium">{ref.service_label}</span>
                        <span className="text-slate-400">·</span>
                        <span>{ref.env_name}</span>
                        <span className={`px-1 rounded text-[9px] font-mono font-bold border ${getTagBadgeStyle(ref.env_tag)}`}>
                          {ref.env_tag}
                        </span>
                        {ref.implicit && <span className="text-[10px] text-slate-400">默认</span>}
                      </button>
                    ))}
                  </div>
                )}
              </CardContent>
            </Card>
          )}
        </div>
      </main>

      {pendingDeleteProfile && (() => {
        const refs = linkedRefsByProfileId.get(pendingDeleteProfile.profile_id) || []
        const refNames = refs.map((r) => `${r.service_label} · ${r.env_name}`).join('、')
        return (
          <ConfirmationDialog
            title={`删除共享凭据「${pendingDeleteProfile.name}」？`}
            description={
              refs.length > 0
                ? `当前有 ${refs.length} 个服务环境正在引用此凭据（${refNames}），删除后其鉴权将失效，请确认。`
                : '删除后该凭据及其加密密钥将无法恢复，请确认。'
            }
            confirmLabel="确认删除"
            destructive
            busy={isDeletingProfile}
            onCancel={() => !isDeletingProfile && setPendingDeleteProfile(null)}
            onConfirm={() => void handleDeleteProfile(pendingDeleteProfile.profile_id)}
          />
        )
      })()}
    </div>
  )
}
