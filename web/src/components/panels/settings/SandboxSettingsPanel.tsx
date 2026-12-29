import React, { useCallback, useEffect, useState } from 'react'
import {
  Activity,
  AlertTriangle,
  Box,
  Camera,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Cpu,
  FileSearch,
  Globe,
  Hand,
  HardDrive,
  Loader2,
  Monitor,
  MousePointerClick,
  PenLine,
  RefreshCw,
  RotateCcw,
  Save,
  Server,
  ShieldCheck,
  Terminal,
  XCircle,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { useApiStore } from '@/stores/apiStore'
import { getAccessToken } from '@/lib/auth'
import { extractApiError } from '@/lib/http'
import { BrowserLiveDrawer } from '../agent/BrowserLiveDrawer'
import { LocalBrowserBridgeCard } from './LocalBrowserBridgeCard'
import { SettingsPageShell, SettingsStickyFooter } from './SettingsPageShell'
import { SETTINGS_SECTION_META } from './settingsNavMeta'

interface SandboxRuntimeSettings {
  code_timeout_seconds: number
  skill_timeout_seconds: number
  timezone: string
  browser_display_mode: 'auto' | 'desktop' | 'headless'
  browser_warm_pool_size: number
  browser_idle_ttl_seconds: number
  coding_egress_domains: string[]
  coding_egress_max_mb: number
}

interface CodingSandboxInfo {
  image: string
  image_ready: boolean
  egress_enabled: boolean
  egress_domains: string[]
  egress_max_mb: number
  egress_presets?: Record<string, { label: string; domains: string[] }>
  docker_network?: string
  require_internal_network?: boolean
  internal_network_verified?: boolean | null
  external_proxy_configured?: boolean
  runtime_policy_ok: boolean
  runtime_policy_error?: string | null
}

interface GatewayProbeEntry {
  url: string
  health_url?: string | null
  gateway_id?: string
  gateway_status?: string
  reachable: boolean
  status: string
  active_sessions?: number
  warm_pool_size?: number
  warm_pool_ready?: number
  error?: string | null
}

interface SandboxDeployment {
  backend: 'docker' | 'remote'
  discovery_mode?: 'registry' | 'static'
  image: string
  docker_runtime: string
  allow_runc_in_production: boolean
  memory_limit: string
  cpus: string
  pids_limit: number
  tmpfs_size: string
  timezone: string
  env_timezone: string
  remote_url: string
  remote_urls?: string[]
  remote_token_configured: boolean
  warm_pool_size: number
  warm_pool_ttl_seconds: number
  preimport_modules: string[]
  preinstalled_packages: string[]
  security_flags: string[]
}

interface SandboxSmokeTest {
  ok: boolean
  latency_ms: number
  uid?: number
  python_version?: string
  tz_offset_hours?: number
  has_pandas?: boolean
  error?: string
}

interface SandboxStatusResponse {
  health: {
    status: 'healthy' | 'degraded' | 'unavailable'
    discovery_mode?: 'registry' | 'static'
    docker_installed?: boolean
    daemon_reachable?: boolean
    docker_version?: string
    image_ready?: boolean
    gateway_reachable?: boolean
    gateway_count?: number
    healthy_gateway_count?: number
    gateways?: GatewayProbeEntry[]
    gateway_health?: {
      image: string
      runtime: string
      warm_pool_size: number
      warm_pool_ready: number
      preimport: string[]
    } | null
    error?: string | null
    fix_hint?: string | null
  }
  runtime_policy: {
    ok: boolean
    error?: string | null
  }
  deployment: SandboxDeployment | null
  browser_sandbox?: {
    backend?: 'docker' | 'remote'
    discovery_mode?: 'registry' | 'static'
    remote_urls?: string[]
    gateway_reachable?: boolean
    gateway_count?: number
    healthy_gateway_count?: number
    gateways?: GatewayProbeEntry[]
    image: string
    image_ready: boolean
    capability_enabled?: boolean | null
    policy_mode?: string | null
    max_concurrent_connections?: number | null
    per_host_requests_per_minute?: number | null
    max_egress_mb?: number | null
    allow_http?: boolean | null
    live_desktop_enabled?: boolean
    env_live_desktop?: boolean
    runtime_policy_ok: boolean
    runtime_policy_error?: string | null
    memory_limit: string
    cpus: string
    pids_limit: number
    shm_size: string
    tmpfs_size: string
    docker_network?: string
    require_internal_network?: boolean
    internal_network_verified?: boolean | null
    external_proxy_configured?: boolean
    warm_pool_size?: number
    warm_pool_ready?: number
    env_warm_pool_size?: number
    idle_ttl_seconds?: number
    env_idle_ttl_seconds?: number
    active_sessions?: number
    fix_hint?: string | null
  } | null
  coding_sandbox?: CodingSandboxInfo | null
  settings: SandboxRuntimeSettings
  limits: {
    min_timeout_seconds: number
    max_timeout_seconds: number
    common_timezones: string[]
  }
  smoke_test: SandboxSmokeTest | null
}

const DEFAULT_SETTINGS: SandboxRuntimeSettings = {
  code_timeout_seconds: 30,
  skill_timeout_seconds: 25,
  timezone: '',
  browser_display_mode: 'auto',
  browser_warm_pool_size: -1,
  browser_idle_ttl_seconds: -1,
  coding_egress_domains: [],
  coding_egress_max_mb: 512,
}

const FALLBACK_CODING_PRESETS: Record<string, { label: string; domains: string[] }> = {
  pypi: { label: 'PyPI (Python)', domains: ['pypi.org', 'files.pythonhosted.org'] },
  npm: { label: 'npm (Node.js)', domains: ['registry.npmjs.org'] },
  github: {
    label: 'GitHub (Git)',
    domains: [
      'github.com',
      'api.github.com',
      'codeload.github.com',
      'objects.githubusercontent.com',
      'raw.githubusercontent.com',
    ],
  },
  cn_mirrors: {
    label: '国内镜像（清华 PyPI / npmmirror）',
    domains: ['pypi.tuna.tsinghua.edu.cn', 'registry.npmmirror.com'],
  },
}

function normalizeDomainList(raw?: unknown): string[] {
  const list = Array.isArray(raw)
    ? raw.map((item) => String(item || '').trim().toLowerCase())
    : String(raw || '')
        .split(/[\s,;]+/)
        .map((item) => item.trim().toLowerCase())
  return Array.from(new Set(list.filter(Boolean)))
}

function normalizeCodingMaxMb(raw?: unknown): number {
  const n = Number(raw)
  if (!Number.isFinite(n)) return 512
  return Math.max(16, Math.min(4096, Math.trunc(n)))
}

function normalizeDisplayMode(raw?: string): 'auto' | 'desktop' | 'headless' {
  return raw === 'desktop' || raw === 'headless' ? raw : 'auto'
}

function normalizeWarmPoolSize(raw?: number): number {
  const n = Number(raw)
  if (!Number.isFinite(n)) return -1
  return Math.max(-1, Math.min(4, Math.trunc(n)))
}

function normalizeIdleTtlSeconds(raw?: number): number {
  const n = Number(raw)
  if (!Number.isFinite(n)) return -1
  const val = Math.trunc(n)
  if (val === -1 || val === 0) return val
  return Math.max(60, Math.min(1800, val))
}

export interface SandboxSettingsPanelProps {
  onDirtyChange?: (dirty: boolean) => void
  onOpenNetworkSettings?: () => void
  onOpenSecuritySettings?: () => void
}

export const SandboxSettingsPanel: React.FC<SandboxSettingsPanelProps> = ({
  onDirtyChange,
  onOpenNetworkSettings,
  onOpenSecuritySettings,
}) => {
  const showToast = useApiStore((state) => state.showToast)
  const [statusData, setStatusData] = useState<SandboxStatusResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [probing, setProbing] = useState(false)
  const [saving, setSaving] = useState(false)
  const [reclaimingBrowsers, setReclaimingBrowsers] = useState(false)
  const [startingStandaloneBrowser, setStartingStandaloneBrowser] = useState(false)
  const [standaloneBrowserSessionId, setStandaloneBrowserSessionId] = useState<string | null>(null)
  const [standaloneBrowserMode, setStandaloneBrowserMode] = useState<'pip' | 'expanded'>('expanded')
  const [loadError, setLoadError] = useState<string | null>(null)
  const [form, setForm] = useState<SandboxRuntimeSettings>(DEFAULT_SETTINGS)
  const [savedForm, setSavedForm] = useState<SandboxRuntimeSettings>(DEFAULT_SETTINGS)
  const [showSecurityDetails, setShowSecurityDetails] = useState(false)
  const [showBrowserDetails, setShowBrowserDetails] = useState(false)

  const fetchStatus = useCallback(async (syncForm = true) => {
    setLoading(true)
    setLoadError(null)
    try {
      const res = await fetch('/api/agent/sandbox/status', { cache: 'no-store' })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '无法读取沙箱状态'))
      }
      const data: SandboxStatusResponse = await res.json()
      setStatusData(data)
      if (syncForm && data.settings) {
        const next: SandboxRuntimeSettings = {
          code_timeout_seconds: Number(data.settings.code_timeout_seconds) || 30,
          skill_timeout_seconds: Number(data.settings.skill_timeout_seconds) || 25,
          timezone: data.settings.timezone || '',
          browser_display_mode: normalizeDisplayMode(data.settings.browser_display_mode),
          browser_warm_pool_size: normalizeWarmPoolSize(data.settings.browser_warm_pool_size),
          browser_idle_ttl_seconds: normalizeIdleTtlSeconds(data.settings.browser_idle_ttl_seconds),
          coding_egress_domains: normalizeDomainList(data.settings.coding_egress_domains),
          coding_egress_max_mb: normalizeCodingMaxMb(data.settings.coding_egress_max_mb),
        }
        setForm(next)
        setSavedForm(next)
      }
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : '读取沙箱状态失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void fetchStatus(true)
  }, [fetchStatus])

  const handleProbe = async () => {
    setProbing(true)
    try {
      const res = await fetch('/api/agent/sandbox/probe', { method: 'POST' })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '沙箱自检失败'))
      }
      const data: SandboxStatusResponse = await res.json()
      setStatusData(data)
      if (data.smoke_test?.ok) {
        showToast(
          { type: 'success', message: `沙箱自检通过（耗时 ${data.smoke_test.latency_ms}ms，UID ${data.smoke_test.uid}）` },
          3500,
        )
      } else {
        showToast({ type: 'error', message: data.smoke_test?.error || '沙箱自检未通过' }, 4500)
      }
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '沙箱自检异常' }, 4000)
    } finally {
      setProbing(false)
    }
  }

  const handleStartStandaloneBrowser = async () => {
    setStartingStandaloneBrowser(true)
    try {
      const token = getAccessToken()
      const res = await fetch('/api/agent/bots/default_assistant/browser/live/start', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        body: JSON.stringify({ takeover: true }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '启动独立浏览器失败'))
      }
      const data = await res.json()
      const sid = String(data?.session_id || '')
      if (!sid) {
        throw new Error('服务端未返回有效浏览器会话 ID')
      }
      setStandaloneBrowserSessionId(sid)
      setStandaloneBrowserMode('expanded')
      void fetchStatus(false)
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '启动独立浏览器失败' }, 4000)
    } finally {
      setStartingStandaloneBrowser(false)
    }
  }

  const handleCloseAllBrowsers = async () => {
    setReclaimingBrowsers(true)
    try {
      const res = await fetch('/api/agent/sandbox/browser/close-all', { method: 'POST' })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '回收活跃浏览器容器失败'))
      }
      const payload = (await res.json()) as { closed?: number; status?: SandboxStatusResponse }
      if (payload.status) {
        setStatusData(payload.status)
      }
      showToast(
        { type: 'success', message: `已回收 ${Number(payload.closed || 0)} 个常驻浏览器容器` },
        3000,
      )
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '回收失败' }, 4000)
    } finally {
      setReclaimingBrowsers(false)
    }
  }

  const handleSave = async () => {
    setSaving(true)
    try {
      const res = await fetch('/api/agent/sandbox/settings', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          code_timeout_seconds: Number(form.code_timeout_seconds),
          skill_timeout_seconds: Number(form.skill_timeout_seconds),
          timezone: form.timezone.trim(),
          browser_display_mode: form.browser_display_mode,
          browser_warm_pool_size: Number(form.browser_warm_pool_size),
          browser_idle_ttl_seconds: Number(form.browser_idle_ttl_seconds),
          coding_egress_domains: normalizeDomainList(form.coding_egress_domains),
          coding_egress_max_mb: normalizeCodingMaxMb(form.coding_egress_max_mb),
        }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '保存沙箱配置失败'))
      }
      const data: SandboxStatusResponse = await res.json()
      setStatusData(data)
      const next: SandboxRuntimeSettings = {
        code_timeout_seconds: Number(data.settings.code_timeout_seconds) || 30,
        skill_timeout_seconds: Number(data.settings.skill_timeout_seconds) || 25,
        timezone: data.settings.timezone || '',
        browser_display_mode: normalizeDisplayMode(data.settings.browser_display_mode),
        browser_warm_pool_size: normalizeWarmPoolSize(data.settings.browser_warm_pool_size),
        browser_idle_ttl_seconds: normalizeIdleTtlSeconds(data.settings.browser_idle_ttl_seconds),
        coding_egress_domains: normalizeDomainList(data.settings.coding_egress_domains),
        coding_egress_max_mb: normalizeCodingMaxMb(data.settings.coding_egress_max_mb),
      }
      setForm(next)
      setSavedForm(next)
      showToast({ type: 'success', message: '沙箱运行配额已保存，新发起的任务将立即生效' }, 3000)
    } catch (err) {
      showToast({ type: 'error', message: err instanceof Error ? err.message : '保存失败' }, 4000)
    } finally {
      setSaving(false)
    }
  }

  const isDirty =
    form.code_timeout_seconds !== savedForm.code_timeout_seconds ||
    form.skill_timeout_seconds !== savedForm.skill_timeout_seconds ||
    form.timezone !== savedForm.timezone ||
    form.browser_display_mode !== savedForm.browser_display_mode ||
    form.browser_warm_pool_size !== savedForm.browser_warm_pool_size ||
    form.browser_idle_ttl_seconds !== savedForm.browser_idle_ttl_seconds ||
    normalizeDomainList(form.coding_egress_domains).join('\n') !==
      normalizeDomainList(savedForm.coding_egress_domains).join('\n') ||
    normalizeCodingMaxMb(form.coding_egress_max_mb) !==
      normalizeCodingMaxMb(savedForm.coding_egress_max_mb)

  useEffect(() => {
    onDirtyChange?.(isDirty)
  }, [isDirty, onDirtyChange])

  const health = statusData?.health
  const dep = statusData?.deployment
  const smoke = statusData?.smoke_test
  const minTimeout = statusData?.limits?.min_timeout_seconds ?? 5
  const maxTimeout = statusData?.limits?.max_timeout_seconds ?? 180
  const tzOptions = statusData?.limits?.common_timezones ?? [
    'Asia/Shanghai',
    'UTC',
    'Asia/Singapore',
    'Asia/Tokyo',
    'Europe/London',
    'America/New_York',
  ]

  const statusMeta =
    health?.status === 'healthy'
      ? {
          label: '健康就绪',
          cls: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/50 dark:text-emerald-300 dark:border-emerald-800',
          Icon: CheckCircle2,
        }
      : health?.status === 'degraded'
      ? {
          label: '策略受限',
          cls: 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/50 dark:text-amber-300 dark:border-amber-800',
          Icon: AlertTriangle,
        }
      : {
          label: '未就绪',
          cls: 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/50 dark:text-rose-300 dark:border-rose-800',
          Icon: XCircle,
        }
  const StatusIcon = statusMeta.Icon

  if (loading && !statusData) {
    return (
      <div className="flex h-full items-center justify-center p-10 text-xs text-slate-500 gap-2">
        <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
        <span>正在探测代码沙箱运行状态...</span>
      </div>
    )
  }

  if (loadError && !statusData) {
    return (
      <div className="mx-auto max-w-2xl p-8 text-center space-y-3">
        <p className="text-sm text-rose-600 dark:text-rose-400">{loadError}</p>
        <Button size="sm" variant="outline" onClick={() => void fetchStatus(true)} className="cursor-pointer">
          <RefreshCw className="h-3.5 w-3.5 mr-1.5" />
          重试加载
        </Button>
      </div>
    )
  }

  return (
    <SettingsPageShell
      title={SETTINGS_SECTION_META.sandbox.label}
      description={SETTINGS_SECTION_META.sandbox.description}
      actions={
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={() => void fetchStatus(false)}
          disabled={loading}
          className="h-8 text-xs cursor-pointer"
        >
          <RefreshCw className={`mr-1.5 h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          刷新状态
        </Button>
      }
      footer={
        <SettingsStickyFooter
          status={
            saving ? (
              <span className="inline-flex items-center gap-2 text-slate-500 dark:text-slate-400">
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
                正在保存沙箱配额…
              </span>
            ) : isDirty ? (
              <span className="text-amber-700 dark:text-amber-400">有未保存的沙箱配额更改</span>
            ) : (
              <span className="text-slate-400 dark:text-slate-500">当前配额已与服务端同步</span>
            )
          }
          actions={
            <>
              <Button
                size="sm"
                variant="outline"
                onClick={() => setForm(DEFAULT_SETTINGS)}
                disabled={saving}
                className="h-8 text-xs cursor-pointer"
              >
                <RotateCcw className="h-3.5 w-3.5 mr-1.5" />
                恢复默认
              </Button>
              <Button
                size="sm"
                onClick={() => void handleSave()}
                disabled={saving || !isDirty}
                className="h-8 text-xs cursor-pointer bg-blue-600 hover:bg-blue-500 text-white"
              >
                {saving ? (
                  <Loader2 className="h-3.5 w-3.5 mr-1.5 animate-spin" />
                ) : (
                  <Save className="h-3.5 w-3.5 mr-1.5" />
                )}
                保存更改
              </Button>
            </>
          }
        />
      }
    >
      <div className="space-y-5">
      {/* 顶部运行状态卡片 */}
      <section className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-5 shadow-2xs space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <Box className="h-4 w-4 text-blue-600 dark:text-blue-400" />
              <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                代码执行沙箱
              </h3>
              <Badge variant="outline" className={`gap-1 ${statusMeta.cls}`}>
                <StatusIcon className="h-3 w-3" />
                <span>{statusMeta.label}</span>
              </Badge>
              {dep && (
                <Badge variant="outline" className="bg-slate-50 text-slate-600 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700">
                  {dep.backend === 'remote' ? '远程 WebSocket 网关' : 'Docker 本地容器'}
                </Badge>
              )}
            </div>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              所有无网代码、受控 Shell 与文件产出共用同一套隔离容器后端。底层安全参数由部署环境变量锁定，页面展示实时健康度并提供轻量超时/时区调节。
            </p>
            <div className="flex flex-wrap items-center gap-1.5 pt-1">
              {[
                'run_python 交互执行',
                'sandbox_shell 受控 Shell',
                '脚本技能运行',
                '文件 / PDF / 图表产出',
              ].map((cap) => (
                <span
                  key={cap}
                  className="rounded-md border border-blue-200/70 bg-blue-50/70 px-2 py-0.5 text-[10px] font-medium text-blue-700 dark:border-blue-800/70 dark:bg-blue-950/50 dark:text-blue-300"
                >
                  {cap}
                </span>
              ))}
            </div>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <Button
              size="sm"
              variant="outline"
              onClick={() => void fetchStatus(false)}
              disabled={loading || probing}
              className="cursor-pointer"
            >
              <RefreshCw className={`h-3.5 w-3.5 mr-1.5 ${loading ? 'animate-spin' : ''}`} />
              刷新状态
            </Button>
            <Button
              size="sm"
              onClick={() => void handleProbe()}
              disabled={probing}
              className="cursor-pointer bg-blue-600 hover:bg-blue-500 text-white"
            >
              {probing ? (
                <Loader2 className="h-3.5 w-3.5 mr-1.5 animate-spin" />
              ) : (
                <Activity className="h-3.5 w-3.5 mr-1.5" />
              )}
              一键自检
            </Button>
          </div>
        </div>

        {health?.error && (
          <div className="rounded-lg border border-rose-200 dark:border-rose-900/60 bg-rose-50/80 dark:bg-rose-950/30 p-3 space-y-2 text-xs">
            <p className="text-rose-700 dark:text-rose-300 font-medium">{health.error}</p>
            {health.fix_hint && (
              <div className="flex items-center gap-2 rounded bg-slate-900 text-slate-100 px-3 py-1.5 font-mono text-[11px] overflow-x-auto">
                <Terminal className="h-3.5 w-3.5 text-emerald-400 shrink-0" />
                <span>{health.fix_hint}</span>
              </div>
            )}
          </div>
        )}

        {smoke && (
          <div
            className={`rounded-lg border p-3 text-xs flex flex-wrap items-center gap-x-4 gap-y-1.5 ${
              smoke.ok
                ? 'border-emerald-200 dark:border-emerald-900/60 bg-emerald-50/70 dark:bg-emerald-950/25 text-emerald-800 dark:text-emerald-200'
                : 'border-rose-200 dark:border-rose-900/60 bg-rose-50/70 dark:bg-rose-950/25 text-rose-700 dark:text-rose-300'
            }`}
          >
            {smoke.ok ? (
              <>
                <span className="font-semibold">✅ 自检通过</span>
                <span className="font-mono">耗时 {smoke.latency_ms}ms</span>
                <span className="font-mono">Python {smoke.python_version}</span>
                <span className="font-mono">UID {smoke.uid}</span>
                <span className="font-mono">UTC{smoke.tz_offset_hours! >= 0 ? `+${smoke.tz_offset_hours}` : smoke.tz_offset_hours}</span>
                <span>{smoke.has_pandas ? 'pandas 已就绪' : '未检测到 pandas'}</span>
              </>
            ) : (
              <span>❌ 自检失败（{smoke.latency_ms}ms）：{smoke.error}</span>
            )}
          </div>
        )}
      </section>

      {/* 部署配置与隔离边界（只读） */}
      {dep && (
        <section className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-5 shadow-2xs space-y-4">
          <div className="flex items-center gap-2">
            <ShieldCheck className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />
            <h4 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
              安全隔离参数
            </h4>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3 text-xs">
            <div className="rounded-lg border border-slate-200/80 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/50 p-3 space-y-1">
              <div className="text-slate-500 flex items-center gap-1.5">
                <Server className="h-3.5 w-3.5" />
                <span>沙箱镜像 / 运行时</span>
              </div>
              <div className="font-mono font-medium text-slate-800 dark:text-slate-100 break-all">
                {dep.image}
              </div>
              <div className="text-[11px] text-slate-500 font-mono">
                runtime: {dep.docker_runtime}
                {health?.docker_version ? ` · Docker ${health.docker_version}` : ''}
              </div>
            </div>

            <div className="rounded-lg border border-slate-200/80 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/50 p-3 space-y-1">
              <div className="text-slate-500 flex items-center gap-1.5">
                <Cpu className="h-3.5 w-3.5" />
                <span>资源硬上限</span>
              </div>
              <div className="font-mono font-medium text-slate-800 dark:text-slate-100">
                {dep.cpus} CPU · {dep.memory_limit} 内存
              </div>
              <div className="text-[11px] text-slate-500 font-mono">
                PIDs ≤ {dep.pids_limit} · tmpfs {dep.tmpfs_size}
              </div>
            </div>

            <div className="rounded-lg border border-slate-200/80 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/50 p-3 space-y-1">
              <div className="text-slate-500 flex items-center gap-1.5">
                <Clock className="h-3.5 w-3.5" />
                <span>生效时区</span>
              </div>
              <div className="font-mono font-medium text-slate-800 dark:text-slate-100">
                {dep.timezone}
              </div>
              <div className="text-[11px] text-slate-500">
                {form.timezone ? '数据库覆盖环境变量' : `跟随部署环境 (${dep.env_timezone})`}
              </div>
            </div>
          </div>

          {dep.backend === 'remote' && (() => {
            const isRegistryMode =
              dep.discovery_mode === 'registry' || health?.discovery_mode === 'registry'
            const gwList = health?.gateways ?? []
            const healthyCount = health?.healthy_gateway_count ?? 0
            const totalCount = health?.gateway_count ?? gwList.length
            return (
              <div className="rounded-lg border border-blue-200/70 dark:border-blue-900/60 bg-blue-50/50 dark:bg-blue-950/20 p-3 space-y-2.5 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div className="space-y-1 min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-slate-500">远程沙箱网关</span>
                      <Badge
                        variant="outline"
                        className="border-blue-200 bg-white/80 text-blue-700 dark:border-blue-800 dark:bg-slate-900 dark:text-blue-300 text-[10px] px-1.5 py-0"
                      >
                        {isRegistryMode ? '数据库自注册发现' : '静态网关配置'}
                      </Badge>
                    </div>
                    <div className="font-mono text-slate-800 dark:text-slate-200 break-all">
                      {isRegistryMode
                        ? `自动发现（在线 ${healthyCount} / ${totalCount} 台网关）`
                        : dep.remote_url || '未配置'}
                    </div>
                    <div className="text-[11px] text-slate-500">
                      Bearer Token：{dep.remote_token_configured ? '已配置' : '未配置（仅建议内网使用）'}
                    </div>
                  </div>
                  {health?.gateway_health && (
                    <div className="flex items-center gap-3 shrink-0">
                      <div className="text-right">
                        <div className="text-[11px] text-slate-500">预热池水位</div>
                        <div className="font-mono text-sm font-semibold text-blue-700 dark:text-blue-300">
                          {health.gateway_health.warm_pool_ready} / {health.gateway_health.warm_pool_size}
                        </div>
                      </div>
                    </div>
                  )}
                </div>
                {gwList.length > 0 && (
                  <div className="flex flex-wrap gap-1.5 pt-1 border-t border-blue-200/60 dark:border-blue-900/50">
                    {gwList.map((gw) => (
                      <span
                        key={`${gw.gateway_id || ''}:${gw.url}`}
                        title={gw.error || gw.url}
                        className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 font-mono text-[11px] ${
                          gw.reachable
                            ? 'border-emerald-200 bg-emerald-50/80 text-emerald-800 dark:border-emerald-800/70 dark:bg-emerald-950/40 dark:text-emerald-300'
                            : 'border-rose-200 bg-rose-50/80 text-rose-700 dark:border-rose-800/70 dark:bg-rose-950/40 dark:text-rose-300'
                        }`}
                      >
                        <span
                          className={`h-1.5 w-1.5 rounded-full ${gw.reachable ? 'bg-emerald-500' : 'bg-rose-500'}`}
                        />
                        <span>{gw.gateway_id || gw.url}</span>
                        <span className="text-[10px] opacity-80">{gw.reachable ? '在线' : '离线'}</span>
                        {gw.gateway_status === 'draining' && (
                          <span className="rounded bg-amber-100 text-amber-800 dark:bg-amber-950/70 dark:text-amber-300 px-1 text-[10px]">
                            draining
                          </span>
                        )}
                      </span>
                    ))}
                  </div>
                )}
              </div>
            )
          })()}

          <div className="rounded-lg border border-slate-200/80 bg-slate-50/50 dark:border-slate-800 dark:bg-slate-950/30">
            <button
              type="button"
              onClick={() => setShowSecurityDetails((v) => !v)}
              aria-expanded={showSecurityDetails}
              className="flex w-full items-center justify-between px-3 py-2 text-xs cursor-pointer"
            >
              <span className="inline-flex items-center gap-1.5 font-medium text-slate-700 dark:text-slate-200">
                <HardDrive className="h-3.5 w-3.5 text-slate-400" />
                <span>查看容器安全标志与预装依赖</span>
              </span>
              <span className="inline-flex items-center gap-1.5 text-[11px] text-slate-500">
                <span className="font-mono">
                  {dep.security_flags.length} 项安全标志 · {dep.preinstalled_packages.length} 个预装库
                </span>
                {showSecurityDetails ? (
                  <ChevronUp className="h-3.5 w-3.5" />
                ) : (
                  <ChevronDown className="h-3.5 w-3.5" />
                )}
              </span>
            </button>
            {showSecurityDetails && (
              <div className="space-y-3 border-t border-slate-200/80 px-3 pb-3 pt-2.5 dark:border-slate-800">
                <div className="space-y-2">
                  <div className="text-[11px] font-medium text-slate-500">默认强制隔离参数</div>
                  <div className="flex flex-wrap gap-1.5">
                    {dep.security_flags.map((flag) => (
                      <span
                        key={flag}
                        className="rounded-md bg-slate-100 dark:bg-slate-800 px-2 py-0.5 font-mono text-[11px] text-slate-700 dark:text-slate-300"
                      >
                        {flag}
                      </span>
                    ))}
                  </div>
                </div>

                <div className="space-y-2">
                  <div className="text-[11px] font-medium text-slate-500">镜像预装数据与文档库</div>
                  <div className="flex flex-wrap gap-1.5">
                    {dep.preinstalled_packages.map((pkg) => (
                      <span
                        key={pkg}
                        className="rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 py-0.5 font-mono text-[11px] text-slate-600 dark:text-slate-300"
                      >
                        {pkg}
                      </span>
                    ))}
                  </div>
                </div>
              </div>
            )}
          </div>
        </section>
      )}

      <LocalBrowserBridgeCard showToast={showToast} />

      {statusData?.browser_sandbox && (() => {
        const bs = statusData.browser_sandbox
        const isRemoteBrowser = bs.backend === 'remote'
        const browserGwList = bs.gateways ?? []
        const browserOnline = Boolean(bs.gateway_reachable ?? bs.image_ready)
        const browserBadgeOk = isRemoteBrowser ? browserOnline : bs.image_ready
        const browserBadgeText = isRemoteBrowser
          ? browserOnline
            ? `远程网关在线 (${bs.healthy_gateway_count ?? 0}/${bs.gateway_count ?? browserGwList.length})`
            : '远程网关离线'
          : bs.image_ready
          ? '镜像就绪'
          : '未构建镜像'
        const browserDiscoveryLabel =
          bs.discovery_mode === 'registry' ? '数据库自注册发现' : '静态地址'
        return (
        <section className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-5 shadow-2xs space-y-4">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="flex items-start gap-3 min-w-0 flex-1">
              <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-sky-50 text-sky-600 ring-1 ring-sky-200/70 dark:bg-sky-950/60 dark:text-sky-400 dark:ring-sky-800/70">
                <Globe className="h-5 w-5" />
              </div>
              <div className="min-w-0 flex-1 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <h4 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                    隔离浏览器（实时桌面）
                  </h4>
                  <span
                    className={`inline-flex items-center gap-1.5 text-xs font-medium ${
                      browserBadgeOk
                        ? 'text-emerald-600 dark:text-emerald-400'
                        : 'text-amber-600 dark:text-amber-400'
                    }`}
                  >
                    <span
                      className={`h-1.5 w-1.5 rounded-full ${
                        browserBadgeOk ? 'bg-emerald-500' : 'bg-amber-500'
                      }`}
                    />
                    {browserBadgeText}
                  </span>
                  {isRemoteBrowser && (
                    <Badge
                      variant="outline"
                      className="border-blue-200 bg-blue-50 text-blue-700 dark:border-blue-800 dark:bg-blue-950/50 dark:text-blue-300"
                    >
                      {browserDiscoveryLabel}
                    </Badge>
                  )}
                  {browserBadgeOk &&
                    (bs.capability_enabled === false ||
                      bs.policy_mode === 'disabled') && (
                      <Badge
                        variant="outline"
                        className="border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
                      >
                        能力未启用
                      </Badge>
                    )}
                </div>
                <p className="text-xs text-slate-500 dark:text-slate-400">
                  容器隔离 Chromium 桌面，支持对话内自动操作、画中画预览与随时人工接管
                </p>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2 shrink-0">
              {(() => {
                const canStartStandalone = Boolean(
                  browserBadgeOk &&
                    bs.capability_enabled !== false &&
                    bs.policy_mode !== 'disabled' &&
                    bs.live_desktop_enabled,
                )
                const disabledReason = !browserBadgeOk
                  ? isRemoteBrowser
                    ? '请确认远程浏览器网关已启动且网络可达'
                    : '请先构建浏览器沙箱镜像'
                  : bs.capability_enabled === false || bs.policy_mode === 'disabled'
                  ? '请先在「网络访问」开启隔离浏览器'
                  : !bs.live_desktop_enabled
                  ? '请先在下方将「浏览器显示模式」切换为完整可视桌面并保存'
                  : '脱离对话直接启动独立浏览器悬浮大窗'
                return (
                  <Button
                    size="sm"
                    onClick={() => void handleStartStandaloneBrowser()}
                    disabled={!canStartStandalone || startingStandaloneBrowser}
                    title={disabledReason}
                    className="h-7 px-2.5 text-[11px] cursor-pointer bg-sky-600 hover:bg-sky-500 text-white"
                  >
                    {startingStandaloneBrowser ? (
                      <Loader2 className="h-3 w-3 mr-1 animate-spin" />
                    ) : (
                      <Monitor className="h-3 w-3 mr-1" />
                    )}
                    {startingStandaloneBrowser ? '启动中…' : '启动独立浏览器'}
                  </Button>
                )
              })()}
              {(statusData.browser_sandbox.active_sessions ?? 0) > 0 && (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => void handleCloseAllBrowsers()}
                  disabled={reclaimingBrowsers}
                  className="h-7 px-2.5 text-[11px] cursor-pointer text-rose-600 border-rose-200 hover:bg-rose-50 dark:text-rose-300 dark:border-rose-800/70 dark:hover:bg-rose-950/40"
                >
                  {reclaimingBrowsers ? (
                    <Loader2 className="h-3 w-3 mr-1 animate-spin" />
                  ) : null}
                  回收活跃容器 ({statusData.browser_sandbox.active_sessions})
                </Button>
              )}
              {onOpenNetworkSettings && (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={onOpenNetworkSettings}
                  className="h-7 px-2.5 text-[11px] cursor-pointer"
                >
                  配置域名策略
                </Button>
              )}
              {onOpenSecuritySettings && (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={onOpenSecuritySettings}
                  className="h-7 px-2.5 text-[11px] cursor-pointer"
                >
                  管理能力开关
                </Button>
              )}
            </div>
          </div>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
            {[
              { icon: Globe, label: '打开网页' },
              { icon: FileSearch, label: '读取页面' },
              { icon: MousePointerClick, label: '点击交互' },
              { icon: PenLine, label: '填写表单' },
              { icon: Camera, label: '网页截图' },
              { icon: Hand, label: '人工接管' },
            ].map(({ icon: Icon, label }) => (
              <div
                key={label}
                className="flex items-center gap-2 rounded-lg border border-slate-200/70 bg-slate-50/70 px-2.5 py-2 text-xs text-slate-700 dark:border-slate-800 dark:bg-slate-950/40 dark:text-slate-200"
              >
                <Icon className="h-3.5 w-3.5 shrink-0 text-sky-600 dark:text-sky-400" />
                <span className="truncate">{label}</span>
              </div>
            ))}
          </div>

          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-600 dark:text-slate-300">
            <span>
              {statusData.browser_sandbox.live_desktop_enabled
                ? '完整可视桌面 (Xvfb + noVNC)'
                : '轻量无头模式 (Headless)'}
            </span>
            <span className="text-slate-300 dark:text-slate-700">·</span>
            <span className="font-mono">
              活跃会话 {statusData.browser_sandbox.active_sessions ?? 0}
            </span>
            <span className="text-slate-300 dark:text-slate-700">·</span>
            <span>
              {statusData.browser_sandbox.warm_pool_size && statusData.browser_sandbox.warm_pool_size > 0
                ? `预热池 ${statusData.browser_sandbox.warm_pool_ready ?? 0}/${statusData.browser_sandbox.warm_pool_size} 就绪`
                : '按需冷启动'}
            </span>
          </div>
          {isRemoteBrowser && browserGwList.length > 0 && (
            <div className="flex flex-wrap gap-1.5 pt-1">
              {browserGwList.map((gw) => (
                <span
                  key={`${gw.gateway_id || ''}:${gw.url}`}
                  title={gw.error || gw.url}
                  className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 font-mono text-[11px] ${
                    gw.reachable
                      ? 'border-emerald-200 bg-emerald-50/80 text-emerald-800 dark:border-emerald-800/70 dark:bg-emerald-950/40 dark:text-emerald-300'
                      : 'border-rose-200 bg-rose-50/80 text-rose-700 dark:border-rose-800/70 dark:bg-rose-950/40 dark:text-rose-300'
                  }`}
                >
                  <span
                    className={`h-1.5 w-1.5 rounded-full ${gw.reachable ? 'bg-emerald-500' : 'bg-rose-500'}`}
                  />
                  <span>{gw.gateway_id || gw.url}</span>
                  <span className="text-[10px] opacity-80">
                    {gw.reachable ? `在线 · 会话 ${gw.active_sessions ?? 0}` : '离线'}
                  </span>
                  {gw.gateway_status === 'draining' && (
                    <span className="rounded bg-amber-100 text-amber-800 dark:bg-amber-950/70 dark:text-amber-300 px-1 text-[10px]">
                      draining
                    </span>
                  )}
                </span>
              ))}
            </div>
          )}

          <div className="rounded-lg border border-slate-200/80 bg-slate-50/50 dark:border-slate-800 dark:bg-slate-950/30">
            <button
              type="button"
              onClick={() => setShowBrowserDetails((v) => !v)}
              aria-expanded={showBrowserDetails}
              className="flex w-full items-center justify-between px-3 py-2 text-xs cursor-pointer"
            >
              <span className="font-medium text-slate-700 dark:text-slate-200">
                查看隔离策略与资源配额详情
              </span>
              {showBrowserDetails ? (
                <ChevronUp className="h-3.5 w-3.5 text-slate-400" />
              ) : (
                <ChevronDown className="h-3.5 w-3.5 text-slate-400" />
              )}
            </button>
            {showBrowserDetails && (
              <div className="space-y-3 border-t border-slate-200/80 px-3 pb-3 pt-2.5 dark:border-slate-800">
                <div className="flex flex-wrap items-center gap-1.5">
                  {[
                    statusData.browser_sandbox.docker_network
                      ? statusData.browser_sandbox.internal_network_verified
                        ? `--internal 硬隔离 (${statusData.browser_sandbox.docker_network})`
                        : `网络 ${statusData.browser_sandbox.docker_network} (待验证)`
                      : '默认 Egress Proxy',
                    ...(statusData.browser_sandbox.external_proxy_configured ? ['独立 Sidecar 代理'] : []),
                    'DNS Pinning',
                    '下载隔离区',
                    '高危截图审批',
                    statusData.browser_sandbox.warm_pool_size && statusData.browser_sandbox.warm_pool_size > 0
                      ? `预热池 ${statusData.browser_sandbox.warm_pool_ready ?? 0}/${statusData.browser_sandbox.warm_pool_size}`
                      : '容器按需启动',
                    statusData.browser_sandbox.idle_ttl_seconds === 0
                      ? '跨轮保活已关闭'
                      : `空闲保活 ${Math.round((statusData.browser_sandbox.idle_ttl_seconds ?? 600) / 60)} 分钟`,
                    ...(typeof statusData.browser_sandbox.allow_http === 'boolean'
                      ? [statusData.browser_sandbox.allow_http ? 'HTTP + HTTPS' : '仅 HTTPS']
                      : []),
                    ...(typeof statusData.browser_sandbox.max_concurrent_connections === 'number'
                      ? [`并发上限 ${statusData.browser_sandbox.max_concurrent_connections}`]
                      : []),
                    ...(typeof statusData.browser_sandbox.per_host_requests_per_minute === 'number'
                      ? [
                          statusData.browser_sandbox.per_host_requests_per_minute > 0
                            ? `单域防洪 ${statusData.browser_sandbox.per_host_requests_per_minute}/分`
                            : '单域防洪 不限',
                        ]
                      : []),
                    ...(typeof statusData.browser_sandbox.max_egress_mb === 'number'
                      ? [
                          statusData.browser_sandbox.max_egress_mb > 0
                            ? `流量上限 ${statusData.browser_sandbox.max_egress_mb}MB`
                            : '流量不限',
                        ]
                      : []),
                  ].map((pill) => (
                    <span
                      key={pill}
                      className="rounded-md border border-slate-200 bg-white px-2 py-0.5 text-[10px] font-medium text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300"
                    >
                      {pill}
                    </span>
                  ))}
                </div>
                <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 text-xs">
                  <div className="rounded-lg border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 p-3 space-y-1">
                    <div className="text-slate-500">浏览器镜像</div>
                    <div className="font-mono font-medium text-slate-800 dark:text-slate-100 break-all">
                      {statusData.browser_sandbox.image}
                    </div>
                  </div>
                  <div className="rounded-lg border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 p-3 space-y-1">
                    <div className="text-slate-500">独立资源配额</div>
                    <div className="font-mono font-medium text-slate-800 dark:text-slate-100">
                      {statusData.browser_sandbox.cpus} CPU · {statusData.browser_sandbox.memory_limit} · PIDs ≤ {statusData.browser_sandbox.pids_limit}
                    </div>
                  </div>
                  <div className="rounded-lg border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 p-3 space-y-1">
                    <div className="text-slate-500">共享内存 / 网络隔离</div>
                    <div className="font-mono font-medium text-slate-800 dark:text-slate-100">
                      SHM {statusData.browser_sandbox.shm_size} ·{' '}
                      {statusData.browser_sandbox.docker_network
                        ? statusData.browser_sandbox.external_proxy_configured
                          ? 'Internal + Sidecar'
                          : statusData.browser_sandbox.docker_network
                        : 'Egress Proxy'}
                    </div>
                  </div>
                  <div className="rounded-lg border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 p-3 space-y-1">
                    <div className="text-slate-500">浏览器预热池</div>
                    <div className="font-mono font-medium text-slate-800 dark:text-slate-100">
                      {statusData.browser_sandbox.warm_pool_size && statusData.browser_sandbox.warm_pool_size > 0
                        ? `${statusData.browser_sandbox.warm_pool_ready ?? 0} / ${statusData.browser_sandbox.warm_pool_size} 就绪`
                        : '未开启（按需冷启）'}
                    </div>
                  </div>
                </div>
              </div>
            )}
          </div>
          {browserBadgeOk &&
            (bs.capability_enabled === false ||
              bs.policy_mode === 'disabled') && (
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-200/80 bg-amber-50/60 dark:border-amber-900/60 dark:bg-amber-950/25 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-300">
                <span>
                  {isRemoteBrowser ? '远程浏览器网关已在线' : '浏览器沙箱镜像已就绪'}，但当前策略为关闭状态，智能体尚无法调用 <code className="rounded bg-white/80 dark:bg-slate-900 px-1 py-0.5 font-mono">browser_*</code> 工具。请前往「安全策略 / 网络访问」开启「隔离浏览器」并设置允许访问的域名范围。
                </span>
                {(onOpenNetworkSettings || onOpenSecuritySettings) && (
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={onOpenNetworkSettings || onOpenSecuritySettings}
                    className="h-6 px-2 text-[11px] cursor-pointer border-amber-300 dark:border-amber-700 shrink-0"
                  >
                    前往开启
                  </Button>
                )}
              </div>
            )}
          {bs.fix_hint && (
            <div className="rounded-lg border border-amber-200/80 bg-amber-50/60 dark:border-amber-900/60 dark:bg-amber-950/25 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-300">
              <span>{isRemoteBrowser ? '远程浏览器网关诊断：' : '如需真机启用浏览器沙箱，请在项目根目录构建镜像：'}</span>
              <code className="ml-1 rounded bg-white/80 dark:bg-slate-900 px-1.5 py-0.5 font-mono">
                {bs.fix_hint}
              </code>
            </div>
          )}
        </section>
        )
      })()}

      {/* 代码开发沙箱（Coding）与出网白名单 */}
      {(() => {
        const cs = statusData?.coding_sandbox
        const presets = cs?.egress_presets && Object.keys(cs.egress_presets).length > 0
          ? cs.egress_presets
          : FALLBACK_CODING_PRESETS
        const currentDomains = normalizeDomainList(form.coding_egress_domains)
        const applyPreset = (presetDomains: string[]) => {
          const allPresent = presetDomains.every((d) => currentDomains.includes(d.toLowerCase()))
          const next = allPresent
            ? currentDomains.filter((d) => !presetDomains.includes(d))
            : Array.from(new Set([...currentDomains, ...presetDomains.map((d) => d.toLowerCase())]))
          setForm((prev) => ({ ...prev, coding_egress_domains: next }))
        }
        return (
          <section className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-5 shadow-2xs space-y-4">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div className="space-y-1">
                <h4 className="text-sm font-semibold text-slate-900 dark:text-slate-100 flex items-center gap-2">
                  <Terminal className="h-4 w-4 text-blue-600 dark:text-blue-400" />
                  <span>代码开发沙箱（Coding）与出网白名单</span>
                </h4>
                <p className="text-xs text-slate-500 dark:text-slate-400">
                  仅作用于切换到 Coding 模板的智能体；默认断网（--network=none），数据分析模板永远保持彻底断网。
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <Badge
                  variant={currentDomains.length > 0 ? 'default' : 'secondary'}
                  className="text-[10px]"
                >
                  {currentDomains.length > 0
                    ? `白名单出网 · ${currentDomains.length} 域名`
                    : '默认断网 (--network=none)'}
                </Badge>
                {cs?.image && (
                  <Badge
                    variant={cs.image_ready ? 'secondary' : 'outline'}
                    className={`text-[10px] font-mono ${
                      cs.image_ready
                        ? 'text-emerald-700 dark:text-emerald-300 border-emerald-200 dark:border-emerald-800'
                        : 'text-amber-700 dark:text-amber-300 border-amber-300 dark:border-amber-700'
                    }`}
                  >
                    {cs.image_ready ? '镜像已就绪' : '镜像待构建'}
                  </Badge>
                )}
              </div>
            </div>

            {cs && !cs.runtime_policy_ok && cs.runtime_policy_error && (
              <div className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50/70 px-3 py-2 text-[11px] text-amber-800 dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-300">
                <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" />
                <span>{cs.runtime_policy_error}</span>
              </div>
            )}

            <div className="space-y-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-xs font-medium text-slate-700 dark:text-slate-300">
                  常用生态预设
                </span>
                {currentDomains.length > 0 && (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    onClick={() => setForm((prev) => ({ ...prev, coding_egress_domains: [] }))}
                    className="h-6 px-2 text-[11px] text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100 cursor-pointer"
                  >
                    清空（恢复断网）
                  </Button>
                )}
              </div>
              <div className="flex flex-wrap gap-1.5">
                {Object.entries(presets).map(([key, preset]) => {
                  const active = preset.domains.every((d) => currentDomains.includes(d.toLowerCase()))
                  return (
                    <button
                      key={key}
                      type="button"
                      aria-pressed={active}
                      onClick={() => applyPreset(preset.domains)}
                      className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-[11px] font-medium transition-colors cursor-pointer ${
                        active
                          ? 'border-blue-300 bg-blue-50 text-blue-700 dark:border-blue-700 dark:bg-blue-950/50 dark:text-blue-300'
                          : 'border-slate-200 bg-slate-50 text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300 dark:hover:bg-slate-800'
                      }`}
                    >
                      <span>{preset.label}</span>
                    </button>
                  )
                })}
              </div>
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-[1fr_220px] gap-4 text-xs">
              <label className="space-y-1.5 block">
                <span className="font-medium text-slate-700 dark:text-slate-300">
                  允许访问的 HTTPS 443 域名（每行一个，禁止 * 与 IP）
                </span>
                <textarea
                  rows={3}
                  spellCheck={false}
                  aria-label="Coding 沙箱允许域名"
                  value={form.coding_egress_domains.join('\n')}
                  placeholder={'pypi.org\nfiles.pythonhosted.org\nregistry.npmjs.org'}
                  onChange={(e) => {
                    const rawLines = e.target.value.split(/[\n,;]+/).map((s) => s.trim()).filter(Boolean)
                    setForm((prev) => ({ ...prev, coding_egress_domains: rawLines }))
                  }}
                  className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-xs font-mono text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/40"
                />
              </label>

              <label className="space-y-1.5 block">
                <span className="font-medium text-slate-700 dark:text-slate-300">
                  单会话出网流量上限（MB）
                </span>
                <input
                  type="number"
                  min={16}
                  max={4096}
                  step={16}
                  aria-label="Coding 沙箱单会话出网流量上限"
                  value={form.coding_egress_max_mb}
                  onChange={(e) =>
                    setForm((prev) => ({
                      ...prev,
                      coding_egress_max_mb: normalizeCodingMaxMb(e.target.value),
                    }))
                  }
                  className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-xs font-mono text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/40"
                />
                <span className="text-[11px] text-slate-400 block">
                  范围 16–4096 MB（默认 512 MB）
                </span>
              </label>
            </div>
          </section>
        )
      })()}

      {/* 轻量运行时配额（可编辑，持久化到数据库） */}
      <section className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-5 shadow-2xs space-y-4">
        <div className="space-y-1">
          <h4 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
            运行配额设置
          </h4>
          <p className="text-xs text-slate-500 dark:text-slate-400">
            保存在服务端数据库配置中，修改后对新发起的对话和脚本技能立即生效，无需重启服务。
          </p>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4 text-xs">
          <label className="space-y-1.5 block">
            <span className="font-medium text-slate-700 dark:text-slate-300">
              单次代码执行超时（秒）
            </span>
            <input
              type="number"
              min={minTimeout}
              max={maxTimeout}
              step={1}
              value={form.code_timeout_seconds}
              onChange={(e) =>
                setForm((prev) => ({ ...prev, code_timeout_seconds: Number(e.target.value) }))
              }
              className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-xs font-mono text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/40"
            />
            <span className="text-[11px] text-slate-400 block">
              范围 {minTimeout}–{maxTimeout} 秒（默认 30 秒，工具等待不计入）
            </span>
          </label>

          <label className="space-y-1.5 block">
            <span className="font-medium text-slate-700 dark:text-slate-300">
              脚本技能执行超时（秒）
            </span>
            <input
              type="number"
              min={minTimeout}
              max={maxTimeout}
              step={1}
              value={form.skill_timeout_seconds}
              onChange={(e) =>
                setForm((prev) => ({ ...prev, skill_timeout_seconds: Number(e.target.value) }))
              }
              className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-xs font-mono text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/40"
            />
            <span className="text-[11px] text-slate-400 block">
              范围 {minTimeout}–{maxTimeout} 秒（默认 25 秒，人工审批等待补偿）
            </span>
          </label>

          <label className="space-y-1.5 block">
            <span className="font-medium text-slate-700 dark:text-slate-300">
              容器默认时区（TZ）
            </span>
            <select
              value={form.timezone}
              onChange={(e) => setForm((prev) => ({ ...prev, timezone: e.target.value }))}
              className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-xs text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/40"
            >
              <option value="">
                跟随部署环境变量{dep?.env_timezone ? `（${dep.env_timezone}）` : ''}
              </option>
              {tzOptions.map((tz) => (
                <option key={tz} value={tz}>
                  {tz}
                </option>
              ))}
            </select>
            <span className="text-[11px] text-slate-400 block">
              影响容器内 <code className="rounded bg-slate-100 dark:bg-slate-800 px-1 py-0.5 font-mono text-[10px] text-slate-600 dark:text-slate-300">datetime.now()</code> 与系统提示词说明
            </span>
          </label>

          <label className="space-y-1.5 block">
            <span className="font-medium text-slate-700 dark:text-slate-300">
              浏览器显示模式
            </span>
            <select
              value={form.browser_display_mode}
              onChange={(e) =>
                setForm((prev) => ({
                  ...prev,
                  browser_display_mode: normalizeDisplayMode(e.target.value),
                }))
              }
              className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-xs text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/40"
            >
              <option value="auto">
                跟随环境变量
                {statusData?.browser_sandbox?.env_live_desktop !== undefined
                  ? statusData.browser_sandbox.env_live_desktop
                    ? '（可视桌面）'
                    : '（无头模式）'
                  : ''}
              </option>
              <option value="desktop">完整可视桌面（Xvfb + noVNC）</option>
              <option value="headless">轻量无头模式（Headless）</option>
            </select>
            <span className="text-[11px] text-slate-400 block">
              新发起的浏览器会话即时生效，免重启切换
            </span>
          </label>

          <label className="space-y-1.5 block">
            <span className="font-medium text-slate-700 dark:text-slate-300">
              浏览器预热池
            </span>
            <select
              value={form.browser_warm_pool_size}
              onChange={(e) =>
                setForm((prev) => ({
                  ...prev,
                  browser_warm_pool_size: normalizeWarmPoolSize(Number(e.target.value)),
                }))
              }
              className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-xs text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/40"
            >
              <option value={-1}>
                跟随环境变量
                {statusData?.browser_sandbox?.env_warm_pool_size !== undefined
                  ? `（${statusData.browser_sandbox.env_warm_pool_size}）`
                  : ''}
              </option>
              <option value={0}>关闭（按需冷启）</option>
              <option value={1}>常驻 1 个预热容器</option>
              <option value={2}>常驻 2 个预热容器</option>
              <option value={3}>常驻 3 个预热容器</option>
              <option value={4}>常驻 4 个预热容器</option>
            </select>
            <span className="text-[11px] text-slate-400 block">
              降低首开延迟；保存后立即预热或回收空闲容器
            </span>
          </label>

          <label className="space-y-1.5 block">
            <span className="font-medium text-slate-700 dark:text-slate-300">
              浏览器空闲保活
            </span>
            <select
              value={form.browser_idle_ttl_seconds}
              onChange={(e) =>
                setForm((prev) => ({
                  ...prev,
                  browser_idle_ttl_seconds: normalizeIdleTtlSeconds(Number(e.target.value)),
                }))
              }
              className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-xs text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/40"
            >
              <option value={-1}>
                跟随环境变量
                {statusData?.browser_sandbox?.env_idle_ttl_seconds !== undefined
                  ? `（${Math.round(statusData.browser_sandbox.env_idle_ttl_seconds / 60)} 分钟）`
                  : ''}
              </option>
              <option value={0}>单轮结束即销毁（不保活）</option>
              <option value={300}>5 分钟（300 秒）</option>
              <option value={600}>10 分钟（600 秒）</option>
              <option value={1200}>20 分钟（1200 秒）</option>
              <option value={1800}>30 分钟（1800 秒）</option>
            </select>
            <span className="text-[11px] text-slate-400 block">
              控制对话结束后容器保留时间，仅新对话或实时操控会续期
            </span>
          </label>
        </div>
      </section>

      <BrowserLiveDrawer
        open={Boolean(standaloneBrowserSessionId)}
        mode={standaloneBrowserMode}
        onModeChange={setStandaloneBrowserMode}
        botId="default_assistant"
        sessionId={standaloneBrowserSessionId || ''}
        onClose={() => setStandaloneBrowserSessionId(null)}
        onSessionClosed={() => {
          setStandaloneBrowserSessionId(null)
          void fetchStatus(false)
        }}
      />
      </div>
    </SettingsPageShell>
  )
}
