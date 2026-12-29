import React, { useCallback, useEffect, useRef, useState } from 'react'
import {
  Check,
  ChevronDown,
  ChevronRight,
  Code2,
  Download,
  ExternalLink,
  Loader2,
  PlugZap,
  RefreshCw,
  Sparkles,
  Terminal,
  Upload,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { MarkdownEditor } from '@/components/common/MarkdownEditor'
import { authHeaders, downloadWithAuth } from '@/lib/auth'
import { parseMcpJsonConfig } from '@/lib/mcp-json-parser'
import { McpToolList, type McpTool, type ToolPolicy } from '../agent/McpToolList'
import { SkillPackagePanel, type SkillVersion } from '../agent/SkillPackagePanel'
import {
  McpAuthSection,
  type CustomHeaderRow,
  type McpAuthType,
  type OAuthStatusState,
} from './McpAuthSection'
import { SkillEnvSection } from './SkillEnvSection'
import { SkillFilesDrawer } from './SkillFilesDrawer'
import { type ExtAsset, ExtRequestError, extRequest } from './types'

const DRAWER_WIDTH_STORAGE_KEY = 'nova_extension_drawer_width'
const DEFAULT_DRAWER_WIDTH = 680
const MIN_DRAWER_WIDTH = 540
const MAX_DRAWER_WIDTH = 1040

function readInitialDrawerWidth(): number {
  try {
    if (typeof localStorage === 'undefined') return DEFAULT_DRAWER_WIDTH
    const raw = Number(localStorage.getItem(DRAWER_WIDTH_STORAGE_KEY))
    if (Number.isFinite(raw) && raw >= MIN_DRAWER_WIDTH && raw <= MAX_DRAWER_WIDTH) return raw
  } catch {
    // Ignore storage access errors.
  }
  return DEFAULT_DRAWER_WIDTH
}

interface McpDiagnosisResult {
  diagnosis: string
  likely_causes: string[]
  suggested_actions: string[]
  source: 'llm' | 'heuristic'
}

const INPUT =
  'h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-xs text-slate-900 focus:border-blue-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'
const TEXTAREA =
  'w-full rounded-lg border border-slate-200 bg-white p-3 text-xs text-slate-900 focus:border-blue-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'
const NEW_SKILL =
  '---\nname: my-skill\ndescription: 说明适用任务与使用时机\nlicense: MIT\n---\n\n在这里编写技能指令。\n'

const ALL_AUTH_TYPES = new Set<string>([
  'none',
  'api-key',
  'bearer',
  'headers',
  'oauth',
  'client-credentials',
  'private-key-jwt',
  'enterprise',
])

const OAUTH_AUTH_TYPES = new Set<string>(['oauth', 'client-credentials', 'private-key-jwt', 'enterprise'])

const CREDENTIAL_WIPING_FIELDS = [
  'url',
  'transport',
  'auth_type',
  'client_id',
  'client_metadata_url',
  'scopes',
  'token_endpoint_auth_method',
  'oauth_issuer',
  'jwt_algorithm',
  'jwt_key_id',
  'idp_issuer',
  'idp_client_id',
  'idp_token_auth_method',
  'subject_token_type',
  'secret_header_names',
  'api_key_header',
  'dynamic_headers',
] as const

const isNetworkPolicyErrorMsg = (message: string) =>
  /内部\s*HTTP|未经批准的内部地址|扩展网络|Fake-IP|批准准确来源|网站规则|部署网络策略阻止|部署级私网例外/.test(message)

interface Props {
  open: boolean
  mode: 'add-mcp' | 'edit-mcp' | 'add-skill' | 'edit-skill'
  asset: ExtAsset | null
  initialStep?: 1 | 2
  canManageTemplates?: boolean
  secretsAvailable?: boolean
  onClose: () => void
  onChanged: (focusAssetId?: string, nextStep?: 1 | 2) => Promise<void>
  onDirtyChange?: (dirty: boolean) => void
  onOpenLegacyAdvanced: (opts: { tab: 'mcp' | 'skill_package'; connectionId?: string; packageId?: string }) => void
  showToast: (toast: { type: 'success' | 'error' | 'info'; message: string }) => void
}

export const ExtensionDrawer: React.FC<Props> = ({
  open,
  mode,
  asset,
  initialStep = 1,
  canManageTemplates = false,
  secretsAvailable = true,
  onClose,
  onChanged,
  onDirtyChange,
  onOpenLegacyAdvanced,
  showToast,
}) => {
  const [addSkillTab, setAddSkillTab] = useState<'upload' | 'markdown'>('upload')
  const [editSkillTab, setEditSkillTab] = useState<'overview' | 'edit-md' | 'upload-zip' | 'env'>('overview')
  const [drawerWidth, setDrawerWidth] = useState<number>(readInitialDrawerWidth)
  const [isResizingDrawer, setIsResizingDrawer] = useState(false)
  const [wideFilesVersion, setWideFilesVersion] = useState<SkillVersion | null>(null)
  const [showServerDocs, setShowServerDocs] = useState(false)
  const [catalogServer, setCatalogServer] = useState<{ name?: string; version?: string } | null>(null)
  const [catalogInstructions, setCatalogInstructions] = useState('')
  const [catalogSyncedAt, setCatalogSyncedAt] = useState<string | number | null>(null)
  const [savingCredentialsOnly, setSavingCredentialsOnly] = useState(false)
  const [diagnosing, setDiagnosing] = useState(false)
  const [diagnosisResult, setDiagnosisResult] = useState<McpDiagnosisResult | null>(null)
  const [mountBots, setMountBots] = useState<Array<{ id: string; name: string; bound: boolean }>>([])
  const [loadingMountBots, setLoadingMountBots] = useState(false)
  const [mountingBotId, setMountingBotId] = useState('')
  const [step, setStep] = useState<1 | 2>(initialStep)
  const [showJsonQuickFill, setShowJsonQuickFill] = useState(false)
  const [quickJsonText, setQuickJsonText] = useState('')
  const [quickJsonError, setQuickJsonError] = useState('')

  const [name, setName] = useState('')
  const [transport, setTransport] = useState<'streamable-http' | 'sse'>('streamable-http')
  const [url, setUrl] = useState('')
  const [authType, setAuthType] = useState<McpAuthType>('none')
  const [apiKeyHeader, setApiKeyHeader] = useState('X-API-Key')
  const [secretValue, setSecretValue] = useState('')
  const [customHeaders, setCustomHeaders] = useState<CustomHeaderRow[]>([])
  const [dynamicHeaders, setDynamicHeaders] = useState<CustomHeaderRow[]>([])
  const [oauthScopes, setOauthScopes] = useState('')
  const [oauthClientId, setOauthClientId] = useState('')
  const [oauthClientSecret, setOauthClientSecret] = useState('')
  const [oauthIssuer, setOauthIssuer] = useState('')
  const [oauthClientMetadataUrl, setOauthClientMetadataUrl] = useState('')
  const [tokenEndpointAuthMethod, setTokenEndpointAuthMethod] = useState<'none' | 'client_secret_post' | 'client_secret_basic'>('client_secret_post')
  const [jwtAlgorithm, setJwtAlgorithm] = useState<'RS256' | 'ES256'>('RS256')
  const [jwtKeyId, setJwtKeyId] = useState('')
  const [privateKeyValue, setPrivateKeyValue] = useState('')
  const [idpIssuer, setIdpIssuer] = useState('')
  const [idpClientId, setIdpClientId] = useState('')
  const [idpClientSecret, setIdpClientSecret] = useState('')
  const [idpSubjectToken, setIdpSubjectToken] = useState('')
  const [idpTokenAuthMethod, setIdpTokenAuthMethod] = useState<'client_secret_basic' | 'client_secret_post'>('client_secret_post')
  const [subjectTokenType, setSubjectTokenType] = useState<'urn:ietf:params:oauth:token-type:id_token' | 'urn:ietf:params:oauth:token-type:access_token'>('urn:ietf:params:oauth:token-type:id_token')

  const [description, setDescription] = useState('')
  const [usageInstructions, setUsageInstructions] = useState('')
  const [showAdvanced, setShowAdvanced] = useState(false)
  const [connectTimeout, setConnectTimeout] = useState(15)
  const [callTimeout, setCallTimeout] = useState(60)
  const [maxConcurrency, setMaxConcurrency] = useState(2)
  const [failureThreshold, setFailureThreshold] = useState(3)
  const [recoveryTimeout, setRecoveryTimeout] = useState(30)

  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<{ ok: boolean; message: string } | null>(null)
  const [syncing, setSyncing] = useState(false)
  const [generatingUsage, setGeneratingUsage] = useState(false)
  const [policySaving, setPolicySaving] = useState(false)
  const [oauthBusy, setOauthBusy] = useState(false)
  const [oauthStatus, setOauthStatus] = useState<OAuthStatusState | null>(null)
  const [oauthLink, setOauthLink] = useState('')
  const [syncError, setSyncError] = useState('')
  const [tools, setTools] = useState<McpTool[]>([])
  const [catalogResources, setCatalogResources] = useState<any[]>([])
  const [catalogResourceTemplates, setCatalogResourceTemplates] = useState<any[]>([])
  const [catalogPrompts, setCatalogPrompts] = useState<any[]>([])
  const [catalogStale, setCatalogStale] = useState(false)
  const [versions, setVersions] = useState<any[]>([])
  const [versionsError, setVersionsError] = useState('')
  const [runtimes, setRuntimes] = useState<any>(null)
  const [skillMd, setSkillMd] = useState(NEW_SKILL)
  const [editSkillMd, setEditSkillMd] = useState('')
  const [editSkillLoadError, setEditSkillLoadError] = useState('')
  const [loadingEditMd, setLoadingEditMd] = useState(false)
  const [editSkillLoadedVersionId, setEditSkillLoadedVersionId] = useState('')
  const [autoInstallSkill, setAutoInstallSkill] = useState(true)
  const [createShared, setCreateShared] = useState(false)
  const [uploadingSkill, setUploadingSkill] = useState(false)
  const [installingSkill, setInstallingSkill] = useState(false)
  const [confirmUninstallSkill, setConfirmUninstallSkill] = useState(false)
  const [confirmCloseDirty, setConfirmCloseDirty] = useState(false)
  const [pendingSecretWipe, setPendingSecretWipe] = useState<boolean>(false)
  const [pendingGoStep2, setPendingGoStep2] = useState<boolean>(true)
  const [cloningMcp, setCloningMcp] = useState(false)
  const [isDraggingZip, setIsDraggingZip] = useState(false)
  const [archiveVersionId, setArchiveVersionId] = useState<string | null>(null)
  const [archiving, setArchiving] = useState(false)
  const [preservedMode, setPreservedMode] = useState<'auto' | 'legacy' | '2026-07-28'>('auto')
  const [initialFormSnap, setInitialFormSnap] = useState('')

  const autoSyncedAssetRef = useRef<string>('')
  const prevAssetIdRef = useRef<string | null>(null)
  const versionsReqEpochRef = useRef(0)
  const catalogReqEpochRef = useRef(0)
  const oauthReqEpochRef = useRef(0)
  const oauthWindowOpenedRef = useRef(false)
  const oauthPollTimerRef = useRef<number | null>(null)
  const oauthPopupRef = useRef<Window | null>(null)

  const stopOAuthPolling = useCallback(() => {
    if (oauthPollTimerRef.current !== null) {
      window.clearInterval(oauthPollTimerRef.current)
      oauthPollTimerRef.current = null
    }
  }, [])

  useEffect(() => {
    return () => {
      stopOAuthPolling()
    }
  }, [stopOAuthPolling])

  const clampDrawerWidth = useCallback((next: number) => {
    const viewportCap = typeof window !== 'undefined' ? Math.max(MIN_DRAWER_WIDTH, window.innerWidth - 48) : MAX_DRAWER_WIDTH
    return Math.round(Math.min(Math.min(MAX_DRAWER_WIDTH, viewportCap), Math.max(MIN_DRAWER_WIDTH, next)))
  }, [])

  const startDrawerResize = (event: React.PointerEvent<HTMLDivElement>) => {
    event.preventDefault()
    const startX = event.clientX
    const startWidth = drawerWidth
    setIsResizingDrawer(true)
    const onMove = (moveEvent: PointerEvent) => {
      setDrawerWidth(clampDrawerWidth(startWidth + (startX - moveEvent.clientX)))
    }
    const onUp = (upEvent: PointerEvent) => {
      const finalWidth = clampDrawerWidth(startWidth + (startX - upEvent.clientX))
      setDrawerWidth(finalWidth)
      setIsResizingDrawer(false)
      try {
        localStorage.setItem(DRAWER_WIDTH_STORAGE_KEY, String(finalWidth))
      } catch {
        // Ignore storage errors.
      }
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
  }

  const isStdioAsset = mode === 'edit-mcp' && asset?.config?.transport === 'stdio'
  const isSharedAsset = Boolean(asset && asset.visibility === 'shared')
  const isTemplateClonedMcp = mode === 'edit-mcp' && Boolean(asset?.config?.template_id)
  const canEditMcp =
    mode === 'add-mcp' ||
    Boolean(asset && (asset.owned || (asset.visibility === 'shared' && canManageTemplates)))
  const canEditMcpDefinition = canEditMcp && !isTemplateClonedMcp
  const canEditSkill =
    mode === 'edit-skill' &&
    Boolean(asset && (asset.owned || (asset.visibility === 'shared' && canManageTemplates)))

  const loadSkillVersions = useCallback(async (assetId: string) => {
    const reqEpoch = ++versionsReqEpochRef.current
    setVersionsError('')
    try {
      const res = await extRequest<{ versions: any[] }>(`/skill-packages/${assetId}/versions`, {
        cache: 'no-store',
      })
      if (reqEpoch !== versionsReqEpochRef.current) return null
      const list = Array.isArray(res?.versions) ? res.versions : []
      setVersions(list)
      return list
    } catch (err: any) {
      if (reqEpoch !== versionsReqEpochRef.current) return null
      setVersions([])
      setVersionsError(String(err?.message || err))
      return null
    }
  }, [])

  const loadOAuthStatus = useCallback(async (assetId: string, expectedVersion?: number) => {
    const reqEpoch = ++oauthReqEpochRef.current
    try {
      const st = await extRequest<OAuthStatusState>(`/mcp/${assetId}/oauth/status`, { cache: 'no-store' })
      if (reqEpoch !== oauthReqEpochRef.current) return null
      if (expectedVersion !== undefined && st.asset_version !== undefined && st.asset_version !== expectedVersion) {
        setOauthStatus(null)
        return null
      }
      setOauthStatus(st)
      return st
    } catch {
      if (reqEpoch !== oauthReqEpochRef.current) return null
      setOauthStatus(null)
      return null
    }
  }, [])

  const loadCatalog = useCallback(async (assetId: string) => {
    const reqEpoch = ++catalogReqEpochRef.current
    try {
      const cat = await extRequest<{
        stale: boolean
        synced_at?: string | number | null
        catalog: {
          server?: { name?: string; version?: string } | null
          instructions?: string
          tools: McpTool[]
          resources?: any[]
          resource_templates?: any[]
          prompts?: any[]
        } | null
      }>(`/mcp/${assetId}/catalog`, { cache: 'no-store' })
      if (reqEpoch !== catalogReqEpochRef.current) return null
      setCatalogStale(Boolean(cat?.stale))
      setCatalogSyncedAt(cat?.synced_at ?? null)
      setCatalogServer(cat?.catalog?.server && typeof cat.catalog.server === 'object' ? cat.catalog.server : null)
      setCatalogInstructions(String(cat?.catalog?.instructions || '').trim())
      const rawTools = Array.isArray(cat?.catalog?.tools) ? cat.catalog.tools : []
      const normalizedTools = rawTools.map((tool) =>
        tool.policy && tool.schema_digest && tool.policy.schema_digest !== tool.schema_digest
          ? { ...tool, policy: null, needs_review: true }
          : { ...tool, needs_review: false },
      )
      setTools(normalizedTools)
      setCatalogResources(Array.isArray(cat?.catalog?.resources) ? cat.catalog.resources : [])
      setCatalogResourceTemplates(
        Array.isArray(cat?.catalog?.resource_templates) ? cat.catalog.resource_templates : [],
      )
      setCatalogPrompts(Array.isArray(cat?.catalog?.prompts) ? cat.catalog.prompts : [])
      return { ...cat, catalog: cat?.catalog ? { ...cat.catalog, tools: normalizedTools } : null }
    } catch {
      if (reqEpoch !== catalogReqEpochRef.current) return null
      setTools([])
      setCatalogServer(null)
      setCatalogInstructions('')
      setCatalogSyncedAt(null)
      setCatalogResources([])
      setCatalogResourceTemplates([])
      setCatalogPrompts([])
      return null
    }
  }, [])

  useEffect(() => {
    if (!open) {
      prevAssetIdRef.current = null
      oauthWindowOpenedRef.current = false
      stopOAuthPolling()
      setConfirmCloseDirty(false)
      setPendingSecretWipe(false)
      setWideFilesVersion(null)
      setShowServerDocs(false)
      setDiagnosisResult(null)
      return
    }
    const prevId = prevAssetIdRef.current
    const currId = asset?.id ?? null
    prevAssetIdRef.current = currId
    const transitionedFromCreate = prevId === null && currId !== null
    setStep(initialStep)
    if (!transitionedFromCreate) {
      setOauthLink('')
      setTestResult(null)
      setSyncError('')
      setDiagnosisResult(null)
      setShowServerDocs(false)
      oauthWindowOpenedRef.current = false
      stopOAuthPolling()
    }
    setSecretValue('')
    setOauthClientSecret('')
    setPrivateKeyValue('')
    setIdpClientSecret('')
    setIdpSubjectToken('')
    setShowAdvanced(false)
    setShowJsonQuickFill(false)
    setQuickJsonText('')
    setQuickJsonError('')
    setOauthStatus(null)
    setCreateShared(false)
    setConfirmUninstallSkill(false)
    setPendingSecretWipe(false)

    if (mode === 'edit-mcp' && asset) {
      const cfg = asset.config || {}
      const hNames: string[] = Array.isArray(cfg.secret_header_names) ? cfg.secret_header_names : []
      const nextTransport: 'streamable-http' | 'sse' = cfg.transport === 'sse' ? 'sse' : 'streamable-http'
      const rawAuth = String(cfg.auth_type || 'none')
      const nextAuth = (ALL_AUTH_TYPES.has(rawAuth) ? rawAuth : 'none') as McpAuthType
      const rawMode = cfg.mode === 'legacy' || cfg.mode === '2026-07-28' ? cfg.mode : 'auto'
      const nextTokenMethod =
        cfg.token_endpoint_auth_method === 'client_secret_basic' ||
        cfg.token_endpoint_auth_method === 'client_secret_post' ||
        cfg.token_endpoint_auth_method === 'none'
          ? cfg.token_endpoint_auth_method
          : nextAuth === 'oauth'
          ? 'none'
          : 'client_secret_post'
      const nextScopes = Array.isArray(cfg.scopes) ? cfg.scopes.join(' ') : ''
      const nextIdpMethod = cfg.idp_token_auth_method === 'client_secret_basic' ? 'client_secret_basic' : 'client_secret_post'
      const nextSubType =
        cfg.subject_token_type === 'urn:ietf:params:oauth:token-type:access_token'
          ? 'urn:ietf:params:oauth:token-type:access_token'
          : 'urn:ietf:params:oauth:token-type:id_token'
      const nextJwtAlg = cfg.jwt_algorithm === 'ES256' ? 'ES256' : 'RS256'

      setName(asset.name)
      setTransport(nextTransport)
      setPreservedMode(rawMode)
      setUrl(String(cfg.url || ''))
      setAuthType(nextAuth)
      setApiKeyHeader(String(cfg.api_key_header || 'X-API-Key'))
      setCustomHeaders(
        hNames.map((h) => ({
          key: String(h),
          value: '',
          configured: Boolean(asset.credentials?.[`header.${h}`]?.configured),
        })),
      )
      const dynRaw = cfg.dynamic_headers && typeof cfg.dynamic_headers === 'object' ? cfg.dynamic_headers : {}
      const dynEntries = Object.entries(dynRaw).map(([k, v]) => ({ key: String(k), value: String(v ?? '') }))
      setDynamicHeaders(dynEntries)
      setOauthScopes(nextScopes)
      setOauthClientId(String(cfg.client_id || ''))
      setOauthIssuer(String(cfg.oauth_issuer || ''))
      setOauthClientMetadataUrl(String(cfg.client_metadata_url || ''))
      setTokenEndpointAuthMethod(nextTokenMethod)
      setJwtAlgorithm(nextJwtAlg)
      setJwtKeyId(String(cfg.jwt_key_id || ''))
      setIdpIssuer(String(cfg.idp_issuer || ''))
      setIdpClientId(String(cfg.idp_client_id || ''))
      setIdpTokenAuthMethod(nextIdpMethod)
      setSubjectTokenType(nextSubType)
      setDescription(String(cfg.description || ''))
      setUsageInstructions(String(cfg.usage_instructions || ''))
      setConnectTimeout(Number(cfg.connect_timeout || 15))
      setCallTimeout(Number(cfg.call_timeout || 60))
      setMaxConcurrency(Number(cfg.max_concurrency || 2))
      setFailureThreshold(Number(cfg.failure_threshold || 3))
      setRecoveryTimeout(Number(cfg.recovery_timeout || 30))
      setInitialFormSnap(
        JSON.stringify([
          asset.name,
          nextTransport,
          String(cfg.url || ''),
          nextAuth,
          String(cfg.api_key_header || 'X-API-Key'),
          hNames,
          dynEntries.map((d) => [d.key, d.value]),
          nextScopes,
          String(cfg.client_id || ''),
          String(cfg.oauth_issuer || ''),
          String(cfg.client_metadata_url || ''),
          nextTokenMethod,
          nextJwtAlg,
          String(cfg.jwt_key_id || ''),
          String(cfg.idp_issuer || ''),
          String(cfg.idp_client_id || ''),
          nextIdpMethod,
          nextSubType,
          String(cfg.description || ''),
          Number(cfg.connect_timeout || 15),
          Number(cfg.call_timeout || 60),
          Number(cfg.max_concurrency || 2),
          Number(cfg.failure_threshold || 3),
          Number(cfg.recovery_timeout || 30),
        ]),
      )
      void loadCatalog(asset.id)
      if (asset.owned && OAUTH_AUTH_TYPES.has(rawAuth)) {
        void loadOAuthStatus(asset.id, asset.version)
      }
    } else if (mode === 'add-mcp') {
      setName('')
      setTransport('streamable-http')
      setPreservedMode('auto')
      setUrl('')
      setAuthType('none')
      setApiKeyHeader('X-API-Key')
      setCustomHeaders([])
      setDynamicHeaders([])
      setOauthScopes('')
      setOauthClientId('')
      setOauthIssuer('')
      setOauthClientMetadataUrl('')
      setTokenEndpointAuthMethod('none')
      setJwtAlgorithm('RS256')
      setJwtKeyId('')
      setIdpIssuer('')
      setIdpClientId('')
      setIdpTokenAuthMethod('client_secret_post')
      setSubjectTokenType('urn:ietf:params:oauth:token-type:id_token')
      setDescription('')
      setUsageInstructions('')
      setConnectTimeout(15)
      setCallTimeout(60)
      setMaxConcurrency(2)
      setFailureThreshold(3)
      setRecoveryTimeout(30)
      setTools([])
      setCatalogResources([])
      setCatalogResourceTemplates([])
      setCatalogPrompts([])
      setCatalogStale(false)
      setInitialFormSnap('')
      autoSyncedAssetRef.current = ''
    } else if (mode === 'edit-skill' && asset) {
      setEditSkillTab('overview')
      setEditSkillMd('')
      setEditSkillLoadError('')
      setEditSkillLoadedVersionId('')
      setVersions([])
      setVersionsError('')
      setArchiveVersionId(null)
      setAutoInstallSkill(true)
      void loadSkillVersions(asset.id)
      void extRequest('/runtimes', { cache: 'no-store' })
        .then((res) => setRuntimes(res))
        .catch(() => setRuntimes(null))
    } else if (mode === 'add-skill') {
      setAddSkillTab('upload')
      setSkillMd(NEW_SKILL)
      setAutoInstallSkill(true)
    }
  }, [open, mode, asset?.id, initialStep, loadCatalog, loadOAuthStatus, loadSkillVersions])

  // Refresh catalog whenever asset version or stale flag changes while drawer stays open.
  useEffect(() => {
    if (!open || mode !== 'edit-mcp' || !asset?.id) return
    void loadCatalog(asset.id)
  }, [open, mode, asset?.id, asset?.version, asset?.catalog?.stale, loadCatalog])

  // Auto-refresh OAuth status when user returns to this tab after opening authorization window.
  useEffect(() => {
    if (!open || mode !== 'edit-mcp' || !asset?.owned || !OAUTH_AUTH_TYPES.has(asset.config?.auth_type || '')) return
    if (!oauthLink && !oauthWindowOpenedRef.current) return
    const handleReturn = () => {
      if (document.visibilityState === 'visible') {
        void loadOAuthStatus(asset.id, asset.version)
      }
    }
    window.addEventListener('focus', handleReturn)
    document.addEventListener('visibilitychange', handleReturn)
    return () => {
      window.removeEventListener('focus', handleReturn)
      document.removeEventListener('visibilitychange', handleReturn)
    }
  }, [open, mode, asset?.id, asset?.owned, asset?.version, asset?.config?.auth_type, oauthLink, loadOAuthStatus])

  useEffect(() => {
    if (!open || mode !== 'edit-skill' || editSkillTab !== 'edit-md' || !asset) return
    const latestVersionId = versions[0]?.id
    if (!latestVersionId || editSkillLoadedVersionId === latestVersionId) return
    let active = true
    setLoadingEditMd(true)
    setEditSkillLoadError('')
    const params = new URLSearchParams({ path: 'SKILL.md' }).toString()
    void extRequest<{ text?: string | null }>(
      `/skill-packages/${encodeURIComponent(asset.id)}/versions/${encodeURIComponent(latestVersionId)}/resources?${params}`,
      { cache: 'no-store' },
    )
      .then((res) => {
        if (!active) return
        if (typeof res?.text !== 'string') {
          setEditSkillMd('')
          setEditSkillLoadError('SKILL.md 超过在线编辑上限或不是纯文本，请下载 ZIP 修改后上传新版本')
          return
        }
        setEditSkillMd(res.text)
        setEditSkillLoadedVersionId(latestVersionId)
      })
      .catch((err: any) => {
        if (!active) return
        const msg = String(err?.message || err)
        setEditSkillLoadError(msg)
        showToast({ type: 'error', message: msg })
      })
      .finally(() => {
        if (active) setLoadingEditMd(false)
      })
    return () => {
      active = false
    }
  }, [open, mode, editSkillTab, asset?.id, versions, editSkillLoadedVersionId, showToast])

  const syncTools = useCallback(async (targetAsset?: ExtAsset | null) => {
    const active = targetAsset || asset
    if (!active) return
    setSyncing(true)
    setSyncError('')
    try {
      if (active.config?.auth_type === 'oauth') {
        try {
          await extRequest<any>(`/mcp/${active.id}/catalog/refresh`, { method: 'POST' })
        } catch (refreshErr: any) {
          const isAuthIssue =
            refreshErr instanceof ExtRequestError
              ? refreshErr.status === 428 || refreshErr.status === 401 || refreshErr.code === 'authorization_required'
              : /授权|oauth|unauthoriz|401/i.test(String(refreshErr?.message || ''))
          if (!isAuthIssue) {
            throw refreshErr
          }
          const authRes = await extRequest<any>(`/mcp/${active.id}/oauth/authorize`, {
            method: 'POST',
          })
          if (authRes?.authorized) {
            setOauthLink('')
            oauthWindowOpenedRef.current = false
            await loadOAuthStatus(active.id, active.version)
          } else if (authRes?.authorization_url) {
            setOauthLink(authRes.authorization_url)
            showToast({ type: 'info', message: '请先在授权页面完成 OAuth 授权，再回来点击同步工具目录' })
            return
          } else {
            throw refreshErr
          }
        }
      } else {
        await extRequest<any>(`/mcp/${active.id}/catalog/refresh`, { method: 'POST' })
      }
      const cat = await loadCatalog(active.id)
      showToast({ type: 'success', message: `已同步 ${cat?.catalog?.tools?.length || 0} 个工具` })
      await onChanged(active.id)
    } catch (err: any) {
      const msg = String(err?.message || err)
      setSyncError(msg)
      showToast({ type: 'error', message: msg })
    } finally {
      setSyncing(false)
    }
  }, [asset, loadCatalog, loadOAuthStatus, onChanged, showToast])

  // Auto-sync tools once per asset version when entering Step 2 on an unsynced or stale asset.
  useEffect(() => {
    if (!open || mode !== 'edit-mcp' || step !== 2 || !asset) return
    if (!asset.owned || !asset.enabled) return
    if (asset.catalog?.synced_at != null && !asset.catalog?.stale) return
    const syncKey = `${asset.id}:${asset.version}`
    if (autoSyncedAssetRef.current === syncKey) return
    const isOAuth = asset.config?.auth_type === 'oauth'
    if (isOAuth && !oauthStatus?.authorized) return
    autoSyncedAssetRef.current = syncKey
    void syncTools(asset)
  }, [open, mode, step, asset?.id, asset?.version, asset?.owned, asset?.enabled, asset?.catalog?.synced_at, asset?.catalog?.stale, asset?.config?.auth_type, oauthStatus?.authorized, syncTools])

  // Load user's bots & binding state in Step 2 so MCP can be mounted immediately without leaving the drawer.
  useEffect(() => {
    if (!open || mode !== 'edit-mcp' || step !== 2 || !asset?.id || !asset.owned || !asset.enabled) {
      setMountBots([])
      return
    }
    let active = true
    const targetAssetId = asset.id
    setLoadingMountBots(true)
    void (async () => {
      try {
        const res = await fetch('/api/agent/bots', { headers: authHeaders(), cache: 'no-store' })
        if (!res.ok) return
        const data = await res.json().catch(() => ({}))
        const list: Array<{ id: string; name?: string }> = Array.isArray(data?.bots) ? data.bots.slice(0, 20) : []
        const enriched = await Promise.all(
          list.map(async (b) => {
            try {
              const bRes = await fetch(`/api/extensions/bots/${encodeURIComponent(b.id)}/bindings`, {
                headers: authHeaders(),
                cache: 'no-store',
              })
              if (!bRes.ok) return { id: b.id, name: b.name || b.id, bound: false }
              const bData = await bRes.json().catch(() => ({}))
              const personal: string[] = Array.isArray(bData?.personal) ? bData.personal : []
              return { id: b.id, name: b.name || b.id, bound: personal.includes(targetAssetId) }
            } catch {
              return { id: b.id, name: b.name || b.id, bound: false }
            }
          }),
        )
        if (active) setMountBots(enriched)
      } catch {
        // Non-blocking convenience panel.
      } finally {
        if (active) setLoadingMountBots(false)
      }
    })()
    return () => {
      active = false
    }
  }, [open, mode, step, asset?.id, asset?.owned, asset?.enabled])

  const handleToggleMountBot = async (botId: string, botName: string, currentlyBound: boolean) => {
    if (!asset?.id || mountingBotId) return
    setMountingBotId(botId)
    try {
      await extRequest(`/bots/${encodeURIComponent(botId)}/bindings/${encodeURIComponent(asset.id)}`, {
        method: currentlyBound ? 'DELETE' : 'PUT',
      })
      setMountBots((prev) => prev.map((b) => (b.id === botId ? { ...b, bound: !currentlyBound } : b)))
      showToast({
        type: 'success',
        message: currentlyBound
          ? `已从「${botName}」解除挂载`
          : `已挂载到「${botName}」，现在去对话即可使用`,
      })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setMountingBotId('')
    }
  }

  const currentFormSnap =
    mode === 'edit-mcp' && asset
      ? JSON.stringify([
          name,
          transport,
          url,
          authType,
          apiKeyHeader,
          customHeaders.map((h) => h.key.trim()).filter(Boolean),
          dynamicHeaders.map((d) => [d.key.trim(), d.value]),
          oauthScopes,
          oauthClientId,
          oauthIssuer,
          oauthClientMetadataUrl,
          tokenEndpointAuthMethod,
          jwtAlgorithm,
          jwtKeyId,
          idpIssuer,
          idpClientId,
          idpTokenAuthMethod,
          subjectTokenType,
          description,
          Number(connectTimeout) || 15,
          Number(callTimeout) || 60,
          Number(maxConcurrency) || 2,
          Number(failureThreshold) || 3,
          Number(recoveryTimeout) || 30,
        ])
      : ''

  const hasPendingSecrets =
    Boolean(secretValue.trim()) ||
    Boolean(oauthClientSecret.trim()) ||
    Boolean(privateKeyValue.trim()) ||
    Boolean(idpClientSecret.trim()) ||
    Boolean(idpSubjectToken.trim()) ||
    customHeaders.some((h) => Boolean(h.value.trim()))

  const isDirty = open
    ? mode === 'edit-mcp' && asset
      ? (canEditMcpDefinition && Boolean(initialFormSnap) && currentFormSnap !== initialFormSnap) ||
        hasPendingSecrets ||
        usageInstructions.trim() !== String(asset.config?.usage_instructions || '').trim()
      : mode === 'add-mcp'
      ? Boolean(name.trim() || url.trim() || description.trim() || hasPendingSecrets)
      : mode === 'edit-skill' && editSkillTab === 'edit-md'
      ? Boolean(editSkillLoadedVersionId && editSkillMd)
      : mode === 'add-skill' && addSkillTab === 'markdown'
      ? skillMd !== NEW_SKILL
      : false
    : false

  useEffect(() => {
    onDirtyChange?.(isDirty)
  }, [isDirty, onDirtyChange])

  const requestClose = useCallback(() => {
    if (isDirty) {
      setConfirmCloseDirty(true)
      return
    }
    onClose()
  }, [isDirty, onClose])

  useEffect(() => {
    if (!open) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !archiveVersionId && !confirmUninstallSkill && !pendingSecretWipe) {
        event.preventDefault()
        requestClose()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [open, archiveVersionId, confirmUninstallSkill, pendingSecretWipe, requestClose])

  if (!open) return null

  const applyQuickJson = () => {
    const parsed = parseMcpJsonConfig(quickJsonText)
    if ('error' in parsed) {
      setQuickJsonError(parsed.error)
      return
    }
    setQuickJsonError('')
    const data = parsed.data
    if (data.name) setName(data.name)
    setTransport(data.transport)
    setUrl(data.url)
    setAuthType(data.authType)
    if (data.authType === 'api-key') {
      setApiKeyHeader(data.apiKeyHeader || 'X-API-Key')
      setSecretValue(data.secretValue || '')
    } else if (data.authType === 'bearer') {
      setSecretValue(data.secretValue || '')
    } else if (data.authType === 'headers') {
      setCustomHeaders((data.customHeaders || []).map((h) => ({ key: h.key, value: h.value })))
    }
    setShowJsonQuickFill(false)
    showToast({
      type: data.warning ? 'info' : 'success',
      message: data.warning || '已解析 JSON 并回填到表单，请核对后保存',
    })
  }

  const buildMcpConfig = () => {
    const baseConfig: Record<string, any> = {
      ...(asset?.config || {}),
      description: description.trim(),
      usage_instructions: usageInstructions.trim(),
      connect_timeout: Number(connectTimeout) || 15,
      call_timeout: Number(callTimeout) || 60,
      max_concurrency: Math.min(4, Math.max(1, Math.round(Number(maxConcurrency) || 2))),
      failure_threshold: Math.min(10, Math.max(1, Math.round(Number(failureThreshold) || 3))),
      recovery_timeout: Math.min(300, Math.max(1, Number(recoveryTimeout) || 30)),
    }

    if (!isStdioAsset && !isTemplateClonedMcp) {
      baseConfig.transport = transport
      baseConfig.mode = transport === 'sse' ? 'legacy' : preservedMode
      baseConfig.url = url.trim()
      baseConfig.auth_type = authType
      // Reset stale auth fields from previously selected auth types
      baseConfig.api_key_header = 'X-API-Key'
      baseConfig.secret_header_names = []
      const dynMap: Record<string, string> = {}
      for (const row of dynamicHeaders) {
        const k = row.key.trim()
        if (k && row.value) dynMap[k] = row.value
      }
      baseConfig.dynamic_headers = dynMap
      baseConfig.scopes = []
      baseConfig.client_id = ''
      baseConfig.oauth_issuer = ''
      baseConfig.client_metadata_url = ''
      baseConfig.token_endpoint_auth_method = 'none'
      baseConfig.jwt_algorithm = 'RS256'
      baseConfig.jwt_key_id = ''
      baseConfig.idp_issuer = ''
      baseConfig.idp_client_id = ''
      if (authType === 'api-key') {
        baseConfig.api_key_header = apiKeyHeader.trim() || 'X-API-Key'
      }
      if (authType === 'headers') {
        const headerNames = Array.from(
          new Set(customHeaders.map((h) => h.key.trim()).filter(Boolean)),
        )
        baseConfig.secret_header_names = headerNames
      }
      if (OAUTH_AUTH_TYPES.has(authType)) {
        const scopes = oauthScopes
          .split(/[\s,]+/)
          .map((s) => s.trim())
          .filter(Boolean)
        baseConfig.scopes = Array.from(new Set(scopes))
        baseConfig.client_id = oauthClientId.trim()
        baseConfig.oauth_issuer = oauthIssuer.trim()
        baseConfig.client_metadata_url = authType === 'oauth' ? oauthClientMetadataUrl.trim() : ''
        if (authType === 'oauth') {
          const hasSecret =
            Boolean(oauthClientSecret.trim()) ||
            Boolean(asset?.credentials?.client_secret?.configured)
          if (hasSecret) {
            baseConfig.token_endpoint_auth_method =
              tokenEndpointAuthMethod === 'client_secret_basic' || tokenEndpointAuthMethod === 'client_secret_post'
                ? tokenEndpointAuthMethod
                : 'client_secret_post'
          } else {
            baseConfig.token_endpoint_auth_method = 'none'
          }
        } else if (authType !== 'private-key-jwt') {
          baseConfig.token_endpoint_auth_method =
            tokenEndpointAuthMethod === 'none' ? 'client_secret_post' : tokenEndpointAuthMethod
        }
        if (authType === 'private-key-jwt') {
          baseConfig.jwt_algorithm = jwtAlgorithm
          baseConfig.jwt_key_id = jwtKeyId.trim()
        }
        if (authType === 'enterprise') {
          baseConfig.idp_issuer = idpIssuer.trim()
          baseConfig.idp_client_id = idpClientId.trim()
          baseConfig.idp_token_auth_method = idpTokenAuthMethod
          baseConfig.subject_token_type = subjectTokenType
        }
      }
    }
    return baseConfig
  }

  const willWipeSecrets = (nextConfig: Record<string, any>): boolean => {
    if (!asset?.owned) return false
    const hasExistingSecrets = Object.values(asset.credentials || {}).some((c) => Boolean(c?.configured))
    if (!hasExistingSecrets) return false
    const prev = asset.config || {}
    return CREDENTIAL_WIPING_FIELDS.some(
      (field) => JSON.stringify(prev[field] ?? null) !== JSON.stringify(nextConfig[field] ?? null),
    )
  }

  const persistMcp = async (skipWipeConfirm = false): Promise<ExtAsset | null> => {
    if (!canEditMcp) return asset
    if (!name.trim()) {
      showToast({ type: 'error', message: '请填写服务名称' })
      return null
    }
    if (!isStdioAsset && !isTemplateClonedMcp && !url.trim()) {
      showToast({ type: 'error', message: '请填写服务地址' })
      return null
    }

    const baseConfig = buildMcpConfig()
    let saved: ExtAsset
    if (isTemplateClonedMcp && asset) {
      // Template-cloned personal MCPs can only mutate personal metadata/credentials, not template definition.
      saved = asset
      if (usageInstructions.trim() !== String(asset.config?.usage_instructions || '').trim()) {
        saved = await extRequest<ExtAsset>(`/mcp/${asset.id}/metadata`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            expected_version: asset.version,
            usage_instructions: usageInstructions.trim(),
          }),
        })
      }
    } else {
      if (!skipWipeConfirm && asset && willWipeSecrets(baseConfig)) {
        setPendingSecretWipe(true)
        return null
      }
      const nextVisibility = asset
        ? asset.visibility
        : canManageTemplates && createShared
        ? 'shared'
        : 'personal'
      saved = await extRequest<ExtAsset>(asset ? `/mcp/${asset.id}` : '/mcp', {
        method: asset ? 'PUT' : 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(
          asset
            ? {
                name: name.trim(),
                config: baseConfig,
                visibility: nextVisibility,
                enabled: asset.enabled,
                expected_version: asset.version,
              }
            : {
                name: name.trim(),
                config: baseConfig,
                visibility: nextVisibility,
                enabled: true,
              },
        ),
      })
    }

    const credValues: Record<string, string> = {}
    if (!isStdioAsset && saved.visibility !== 'shared') {
      if (authType === 'bearer' && secretValue.trim()) {
        credValues.token = secretValue.trim()
      } else if (authType === 'api-key' && secretValue.trim()) {
        credValues.api_key = secretValue.trim()
      } else if (authType === 'headers') {
        for (const row of customHeaders) {
          const k = row.key.trim()
          if (k && row.value.trim()) {
            credValues[`header.${k}`] = row.value.trim()
          }
        }
      } else if ((authType === 'oauth' || authType === 'client-credentials') && oauthClientSecret.trim()) {
        credValues.client_secret = oauthClientSecret.trim()
      } else if (authType === 'private-key-jwt' && privateKeyValue.trim()) {
        credValues.private_key = privateKeyValue.trim()
      } else if (authType === 'enterprise') {
        if (oauthClientSecret.trim()) credValues.client_secret = oauthClientSecret.trim()
        if (idpClientSecret.trim()) credValues['idp.client_secret'] = idpClientSecret.trim()
        if (idpSubjectToken.trim()) credValues['idp.subject_token'] = idpSubjectToken.trim()
      }
    }

    let finalAsset = saved
    if (Object.keys(credValues).length > 0 && saved?.id) {
      try {
        finalAsset = await extRequest<ExtAsset>(`/mcp/${saved.id}/credentials`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            values: credValues,
            expected_version: saved.version,
          }),
        })
      } catch (credErr: any) {
        // Step 1 already succeeded: sync parent state so retry uses the fresh version instead of 409.
        await onChanged(saved.id)
        throw new Error(`连接配置已保存，但凭据保存失败：${String(credErr?.message || credErr)}`)
      }
      setSecretValue('')
      setOauthClientSecret('')
      setPrivateKeyValue('')
      setIdpClientSecret('')
      setIdpSubjectToken('')
      if (authType === 'headers') {
        setCustomHeaders((prev) =>
          prev.map((row) => {
            const k = row.key.trim()
            return k && credValues[`header.${k}`] !== undefined
              ? { ...row, value: '', configured: true }
              : row
          }),
        )
      }
    }

    if (mode === 'edit-mcp' && currentFormSnap) {
      setInitialFormSnap(currentFormSnap)
    }

    return finalAsset
  }

  const saveMcp = async (goStep2 = false, skipWipeConfirm = false) => {
    // In Step 2, only save usage_instructions via PATCH /metadata so synced catalog stays fresh!
    if (mode === 'edit-mcp' && asset && !goStep2) {
      setSaving(true)
      try {
        const updated = await extRequest<ExtAsset>(`/mcp/${asset.id}/metadata`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            expected_version: asset.version,
            usage_instructions: usageInstructions.trim(),
          }),
        })
        showToast({ type: 'success', message: '已保存使用说明（工具目录保持有效）' })
        await onChanged(updated.id)
      } catch (err: any) {
        showToast({ type: 'error', message: String(err?.message || err) })
      } finally {
        setSaving(false)
      }
      return
    }
    // In Step 1, if editing an existing MCP with no local changes, advance directly without bumping version!
    if (
      goStep2 &&
      mode === 'edit-mcp' &&
      asset &&
      (!canEditMcpDefinition || (Boolean(initialFormSnap) && currentFormSnap === initialFormSnap)) &&
      !hasPendingSecrets
    ) {
      setStep(2)
      return
    }
    setPendingGoStep2(goStep2)
    setSaving(true)
    try {
      const finalAsset = await persistMcp(skipWipeConfirm)
      if (!finalAsset) return
      showToast({ type: 'success', message: asset ? '已保存 MCP 设置' : '已创建 MCP 服务' })
      await onChanged(finalAsset.id, goStep2 ? 2 : undefined)
      if (goStep2) setStep(2)
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setSaving(false)
    }
  }

  const handleCloneSharedMcp = async () => {
    if (!asset || cloningMcp) return
    setCloningMcp(true)
    try {
      const copyName = `${asset.name}（我的连接）`.slice(0, 128)
      const cloned = await extRequest<ExtAsset>(`/mcp/${asset.id}/clone`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: copyName }),
      })
      showToast({ type: 'success', message: `已创建个人连接「${cloned.name}」，请填写个人凭据后使用` })
      await onChanged(cloned.id, 1)
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setCloningMcp(false)
    }
  }

  const handleClearCredential = async (field: string) => {
    if (!asset || oauthBusy) return
    setOauthBusy(true)
    try {
      await extRequest<ExtAsset>(`/mcp/${asset.id}/credentials`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ values: { [field]: null }, expected_version: asset.version }),
      })
      showToast({ type: 'success', message: '已清除该凭据' })
      await onChanged(asset.id)
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setOauthBusy(false)
    }
  }

  const handleSaveCredentialsOnly = async (values: Record<string, string | null>) => {
    if (!asset || savingCredentialsOnly || Object.keys(values).length === 0) return
    setSavingCredentialsOnly(true)
    try {
      await extRequest<ExtAsset>(`/mcp/${asset.id}/credentials`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ values, expected_version: asset.version }),
      })
      if ('api_key' in values || 'token' in values) setSecretValue('')
      if ('client_secret' in values) setOauthClientSecret('')
      if ('private_key' in values) setPrivateKeyValue('')
      if ('idp.client_secret' in values) setIdpClientSecret('')
      if ('idp.subject_token' in values) setIdpSubjectToken('')
      if (Object.keys(values).some((k) => k.startsWith('header.'))) {
        setCustomHeaders((prev) =>
          prev.map((row) =>
            `header.${row.key.trim()}` in values ? { ...row, value: '', configured: true } : row,
          ),
        )
      }
      showToast({ type: 'success', message: '个人凭据已加密保存' })
      await onChanged(asset.id)
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setSavingCredentialsOnly(false)
    }
  }

  const handleDiagnoseFailure = async (errorMessage: string, stage: 'test' | 'sync') => {
    if (!asset?.id || diagnosing || !errorMessage.trim()) return
    setDiagnosing(true)
    setDiagnosisResult(null)
    try {
      const res = await extRequest<McpDiagnosisResult>(`/mcp/${asset.id}/diagnose`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ error_message: errorMessage, stage }),
      })
      if (res?.diagnosis) {
        setDiagnosisResult(res)
      }
    } catch (err: any) {
      showToast({ type: 'error', message: `诊断失败：${String(err?.message || err)}` })
    } finally {
      setDiagnosing(false)
    }
  }

  const handleTestConnection = async () => {
    if (testing || saving) return
    setTesting(true)
    setTestResult(null)
    setDiagnosisResult(null)
    try {
      let target = asset
      if (canEditMcp && (!asset || (canEditMcpDefinition && currentFormSnap !== initialFormSnap) || hasPendingSecrets)) {
        const saved = await persistMcp()
        if (!saved?.id) return
        target = saved
        await onChanged(saved.id)
      }
      if (!target?.id) return
      const res = await extRequest<{ connected?: boolean; protocol_version?: string; tool_count?: number; synced?: boolean }>(
        `/mcp/${target.id}/test`,
        { method: 'POST' },
      )
      if (res?.synced !== false) {
        await loadCatalog(target.id)
      }
      await onChanged(target.id)
      const message =
        res?.synced !== false
          ? `测试成功并已同步 ${res?.tool_count ?? 0} 个工具（协议 ${res?.protocol_version || 'MCP'}）`
          : `连接成功（协议 ${res?.protocol_version || 'MCP'}，发现 ${res?.tool_count ?? 0} 个工具）`
      setTestResult({ ok: true, message })
      showToast({ type: 'success', message })
    } catch (err: any) {
      const msg = String(err?.message || err)
      setTestResult({ ok: false, message: msg })
      showToast({ type: 'error', message: msg })
    } finally {
      setTesting(false)
    }
  }

  const handleStartOAuth = async () => {
    setOauthBusy(true)
    try {
      let target = asset
      if (!target || (canEditMcpDefinition && currentFormSnap !== initialFormSnap) || hasPendingSecrets) {
        const saved = await persistMcp()
        if (!saved?.id) return
        target = saved
        await onChanged(saved.id)
      }
      const authRes = await extRequest<{ authorized?: boolean; authorization_url?: string }>(
        `/mcp/${target.id}/oauth/authorize`,
        { method: 'POST' },
      )
      if (authRes?.authorized) {
        setOauthLink('')
        oauthWindowOpenedRef.current = false
        await loadOAuthStatus(target.id, target.version)
        await onChanged(target.id)
        showToast({ type: 'success', message: 'OAuth 已授权，可直接同步工具目录' })
      } else if (authRes?.authorization_url) {
        setOauthLink(authRes.authorization_url)
        oauthWindowOpenedRef.current = true
        stopOAuthPolling()
        const left = Math.max(0, Math.round(window.screenX + (window.outerWidth - 600) / 2))
        const top = Math.max(0, Math.round(window.screenY + (window.outerHeight - 720) / 2))
        const popup = window.open(
          authRes.authorization_url,
          'nova_mcp_oauth',
          `width=600,height=720,left=${left},top=${top},resizable=yes,scrollbars=yes`,
        )
        oauthPopupRef.current = popup
        showToast({ type: 'info', message: '已打开授权弹窗，完成授权后将自动关闭并刷新状态' })
        const targetId = target.id
        const startedAt = Date.now()
        const wasAuthorized = Boolean(oauthStatus?.authorized)
        const expectedVer = target.version
        oauthPollTimerRef.current = window.setInterval(() => {
          void (async () => {
            try {
              const st = await extRequest<OAuthStatusState>(`/mcp/${targetId}/oauth/status`, { cache: 'no-store' })
              const freshAuth = Boolean(st?.authorized) && (!wasAuthorized || st.asset_version !== expectedVer)
              if (freshAuth || (Boolean(st?.authorized) && popup?.closed)) {
                stopOAuthPolling()
                try { oauthPopupRef.current?.close() } catch { /* ignore */ }
                oauthPopupRef.current = null
                setOauthLink('')
                oauthWindowOpenedRef.current = false
                setOauthStatus(st)
                await onChanged(targetId)
                showToast({ type: 'success', message: 'OAuth 授权成功' })
                if (step === 2) {
                  void syncTools(target)
                }
                return
              }
            } catch {
              /* transient; keep polling */
            }
            if (popup?.closed || Date.now() - startedAt > 10 * 60 * 1000) {
              stopOAuthPolling()
              void loadOAuthStatus(targetId)
              void onChanged(targetId)
            }
          })()
        }, 1500)
      }
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setOauthBusy(false)
    }
  }

  const handleRevokeOAuth = async () => {
    if (!asset) return
    setOauthBusy(true)
    try {
      const value = await extRequest<{
        disconnected?: boolean
        remote_revocation?: { state?: string; retry_available?: boolean } | null
      }>(`/mcp/${asset.id}/oauth/revoke`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ expected_version: asset.version }),
      })
      setOauthLink('')
      oauthWindowOpenedRef.current = false
      await onChanged(asset.id)
      await loadOAuthStatus(asset.id)
      if (value?.disconnected === false) {
        showToast({
          type: 'info',
          message: '上一次远端撤销尚未完成，当前本地授权仍保留，请稍后重试远端撤销',
        })
      } else if (value?.remote_revocation?.state && ['failed', 'partial', 'unknown'].includes(value.remote_revocation.state)) {
        showToast({
          type: 'info',
          message: `本地授权已断开，但远端撤销状态为「${value.remote_revocation.state}」，可稍后重试`,
        })
      } else {
        showToast({ type: 'success', message: '已撤销 OAuth 授权并断开连接' })
      }
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
      await onChanged(asset.id)
      await loadOAuthStatus(asset.id)
    } finally {
      setOauthBusy(false)
    }
  }

  const handleGenerateUsage = async () => {
    if (!asset || generatingUsage) return
    setGeneratingUsage(true)
    try {
      const res = await extRequest<{ usage_instructions: string; source: string }>(
        `/mcp/${asset.id}/generate-usage`,
        { method: 'POST' },
      )
      if (res?.usage_instructions) {
        setUsageInstructions(res.usage_instructions)
        showToast({
          type: 'success',
          message: res.source === 'llm' ? '已根据工具目录 AI 生成使用说明' : '已根据工具目录生成基础使用说明（请按需润色后保存）',
        })
      }
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setGeneratingUsage(false)
    }
  }

  const updateSingleToolPolicy = async (toolName: string, patch: ToolPolicy) => {
    if (!asset || policySaving) return
    const target = tools.find((t) => t.name === toolName)
    if (!target?.schema_digest) return
    const merged: ToolPolicy = {
      enabled: patch.enabled ?? target.policy?.enabled ?? false,
      risk: patch.risk ?? target.policy?.risk ?? 'write',
      require_approval: patch.require_approval ?? target.policy?.require_approval ?? true,
    }
    setPolicySaving(true)
    try {
      await extRequest(`/mcp/${asset.id}/tools/${encodeURIComponent(toolName)}/policy`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          schema_digest: target.schema_digest,
          enabled: Boolean(merged.enabled),
          risk: merged.risk === 'read' || merged.risk === 'destructive' ? merged.risk : 'write',
          require_approval: Boolean(merged.require_approval),
        }),
      })
      setTools((prev) =>
        prev.map((t) =>
          t.name === toolName
            ? {
                ...t,
                policy: merged,
                approval_grant:
                  !merged.enabled || merged.risk === 'destructive' ? null : t.approval_grant,
              }
            : t,
        ),
      )
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setPolicySaving(false)
    }
  }

  const revokeToolApprovalGrant = async (toolName: string) => {
    if (!asset || policySaving) return
    setPolicySaving(true)
    try {
      await extRequest(`/mcp/${asset.id}/approval-grants/${encodeURIComponent(toolName)}`, {
        method: 'DELETE',
      })
      setTools((prev) =>
        prev.map((t) => (t.name === toolName ? { ...t, approval_grant: null } : t)),
      )
      showToast({ type: 'success', message: `已撤销「${toolName}」的始终允许授权` })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setPolicySaving(false)
    }
  }

  const updateBatchToolPolicies = async (names: string[], patch: ToolPolicy) => {
    if (!asset || policySaving || names.length === 0) return
    const targetSet = new Set(names)
    const policyMap: Record<string, { schema_digest: string; enabled: boolean; risk: 'read' | 'write' | 'destructive'; require_approval: boolean }> = {}
    for (const tool of tools) {
      if (!tool.schema_digest) continue
      const isTarget = targetSet.has(tool.name)
      const enabled = isTarget ? (patch.enabled ?? tool.policy?.enabled ?? false) : Boolean(tool.policy?.enabled)
      const rawRisk = isTarget ? (patch.risk ?? tool.policy?.risk ?? 'write') : (tool.policy?.risk ?? 'write')
      const risk: 'read' | 'write' | 'destructive' = rawRisk === 'read' || rawRisk === 'destructive' ? rawRisk : 'write'
      const requireApproval =
        risk !== 'read' ? true : isTarget ? (patch.require_approval ?? tool.policy?.require_approval ?? true) : (tool.policy?.require_approval ?? true)
      policyMap[tool.name] = {
        schema_digest: tool.schema_digest,
        enabled: Boolean(enabled),
        risk,
        require_approval: Boolean(requireApproval),
      }
    }
    setPolicySaving(true)
    try {
      const result = await extRequest<{ catalog: { stale: boolean; catalog: { tools: McpTool[] } | null } }>(
        `/mcp/${asset.id}/setup`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            expected_version: asset.version,
            tools: policyMap,
          }),
        },
      )
      const rawTools = Array.isArray(result?.catalog?.catalog?.tools) ? result.catalog.catalog.tools : []
      if (rawTools.length) {
        setTools(
          rawTools.map((tool) =>
            tool.policy && tool.schema_digest && tool.policy.schema_digest !== tool.schema_digest
              ? { ...tool, policy: null, needs_review: true }
              : { ...tool, needs_review: false },
          ),
        )
      } else {
        await loadCatalog(asset.id)
      }
      showToast({ type: 'success', message: `已原子批量更新 ${names.length} 个工具权限` })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
      await loadCatalog(asset.id)
    } finally {
      setPolicySaving(false)
    }
  }

  const maybeInstallNewSkill = async (res: any) => {
    const assetId = res?.asset?.id
    const versionId = res?.version?.id
    if (autoInstallSkill && assetId && versionId) {
      try {
        await extRequest(`/skill-packages/${assetId}/install`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ version_id: versionId, expected_generation: 0 }),
        })
        return true
      } catch (installErr: any) {
        // Step 1 succeeded: sync parent state so retry never hits 409 duplicate name.
        await onChanged(assetId)
        throw new Error(`技能包已创建，但自动安装失败：${String(installErr?.message || installErr)}`)
      }
    }
    return false
  }

  const uploadSkillZip = async (file: File) => {
    if (file.size > 16 * 1024 * 1024) {
      showToast({ type: 'error', message: '技能 ZIP 不能超过 16 MiB' })
      return
    }
    setUploadingSkill(true)
    try {
      const form = new FormData()
      form.append('file', file)
      const visibility = canManageTemplates && createShared ? 'shared' : 'personal'
      const res = await extRequest<any>(`/skill-packages/import?visibility=${visibility}`, { method: 'POST', body: form })
      const installed = await maybeInstallNewSkill(res)
      showToast({
        type: 'success',
        message: installed ? '技能包已导入并自动安装启用' : '技能包已导入，请在详情中确认安装',
      })
      await onChanged(res?.asset?.id)
      onClose()
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setUploadingSkill(false)
    }
  }

  const saveSkillMarkdown = async () => {
    setUploadingSkill(true)
    try {
      const visibility = canManageTemplates && createShared ? 'shared' : 'personal'
      const res = await extRequest<any>('/skill-packages', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ markdown: skillMd, visibility }),
      })
      const installed = await maybeInstallNewSkill(res)
      showToast({
        type: 'success',
        message: installed ? '技能包已保存并自动安装启用' : '技能包已保存',
      })
      await onChanged(res?.asset?.id)
      onClose()
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setUploadingSkill(false)
    }
  }

  const saveEditedSkillMarkdown = async () => {
    if (!asset || uploadingSkill || loadingEditMd || editSkillLoadError) return
    setUploadingSkill(true)
    try {
      const res = await extRequest<any>(`/skill-packages/${asset.id}/markdown`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ markdown: editSkillMd, expected_version: asset.version }),
      })
      let installed = false
      if (autoInstallSkill && res?.version?.id) {
        try {
          await extRequest(`/skill-packages/${asset.id}/install`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              version_id: res.version.id,
              expected_generation: asset.install?.generation || 0,
            }),
          })
          installed = true
        } catch (installErr: any) {
          await loadSkillVersions(asset.id)
          await onChanged(asset.id)
          throw new Error(`新版本已发布，但自动安装失败：${String(installErr?.message || installErr)}`)
        }
      }
      await loadSkillVersions(asset.id)
      await onChanged(asset.id)
      setEditSkillLoadedVersionId('')
      setEditSkillTab('overview')
      showToast({
        type: 'success',
        message: installed ? '已发布新版本并自动安装启用' : '已发布新版本',
      })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setUploadingSkill(false)
    }
  }

  const uploadSkillUpgradeZip = async (file: File) => {
    if (!asset || uploadingSkill) return
    if (file.size > 16 * 1024 * 1024) {
      showToast({ type: 'error', message: '技能 ZIP 不能超过 16 MiB' })
      return
    }
    setUploadingSkill(true)
    try {
      const form = new FormData()
      form.append('file', file)
      const query = new URLSearchParams({
        asset_id: asset.id,
        expected_version: String(asset.version),
      }).toString()
      const res = await extRequest<any>(`/skill-packages/import?${query}`, {
        method: 'POST',
        body: form,
      })
      let installed = false
      if (autoInstallSkill && res?.version?.id) {
        try {
          await extRequest(`/skill-packages/${asset.id}/install`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              version_id: res.version.id,
              expected_generation: asset.install?.generation || 0,
            }),
          })
          installed = true
        } catch (installErr: any) {
          await loadSkillVersions(asset.id)
          await onChanged(asset.id)
          throw new Error(`新版本已上传，但自动安装失败：${String(installErr?.message || installErr)}`)
        }
      }
      await loadSkillVersions(asset.id)
      await onChanged(asset.id)
      setEditSkillLoadedVersionId('')
      setEditSkillTab('overview')
      showToast({
        type: 'success',
        message: installed ? '已上传新版本并自动安装启用' : '已上传新版本',
      })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setUploadingSkill(false)
    }
  }

  const handleUninstallSkill = async () => {
    if (!asset?.install || installingSkill) return
    setConfirmUninstallSkill(false)
    setInstallingSkill(true)
    try {
      await extRequest(`/skill-packages/${asset.id}/install?expected_generation=${asset.install.generation}`, {
        method: 'DELETE',
      })
      showToast({ type: 'success', message: `已卸载「${asset.name}」的个人安装` })
      await loadSkillVersions(asset.id)
      await onChanged(asset.id)
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setInstallingSkill(false)
    }
  }

  const handleConfirmArchive = async () => {
    if (!asset || !archiveVersionId || archiving) return
    const targetVersionId = archiveVersionId
    setArchiveVersionId(null)
    setArchiving(true)
    try {
      await extRequest(`/skill-packages/${asset.id}/versions/${encodeURIComponent(targetVersionId)}`, {
        method: 'DELETE',
      })
      await loadSkillVersions(asset.id)
      await onChanged(asset.id)
      showToast({ type: 'success', message: '历史版本已归档' })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setArchiving(false)
    }
  }

  const title =
    mode === 'add-mcp'
      ? '添加 MCP 服务'
      : mode === 'edit-mcp'
      ? asset?.name || '编辑 MCP 服务'
      : mode === 'add-skill'
      ? '添加技能包'
      : asset?.name || '管理技能包'

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={title}
      className="fixed inset-0 z-50 flex justify-end bg-slate-900/40 backdrop-blur-[1px]"
    >
      <div
        style={{ width: `min(100vw, ${drawerWidth}px)` }}
        className="relative flex h-full w-full flex-col border-l border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900"
      >
        {/* Left-edge Resize Handle */}
        <div
          role="separator"
          aria-orientation="vertical"
          aria-label="调整抽屉宽度"
          onPointerDown={startDrawerResize}
          className={`absolute inset-y-0 left-0 z-10 w-1.5 -translate-x-1/2 cursor-col-resize transition-colors ${
            isResizingDrawer ? 'bg-blue-500/70' : 'hover:bg-blue-400/60'
          }`}
        />
        {/* Drawer Header */}
        <header className="flex shrink-0 items-center justify-between gap-3 border-b border-slate-200 px-5 py-4 dark:border-slate-800">
          <div className="min-w-0">
            <h2 className="truncate text-base font-bold text-slate-900 dark:text-slate-100">{title}</h2>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              {mode === 'edit-mcp'
                ? '第 1 步配置连接与认证，第 2 步同步工具权限与使用说明'
                : mode === 'add-mcp'
                ? '填写服务地址与认证信息，也支持展开粘贴 mcpServers JSON 快速回填'
                : mode === 'edit-skill'
                ? canEditSkill
                  ? '查看版本文件、在线编辑 SKILL.md 或上传新 ZIP 升级版本'
                  : '查看技能版本、文件目录与安装状态'
                : '支持拖拽/上传 ZIP 包或在线编写标准 SKILL.md'}
            </p>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            {mode === 'edit-mcp' && isSharedAsset && asset?.enabled && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={cloningMcp}
                onClick={() => void handleCloneSharedMcp()}
                className="h-8 text-xs cursor-pointer"
              >
                {cloningMcp ? '创建中…' : '创建个人连接'}
              </Button>
            )}
            {mode === 'edit-skill' && asset?.install && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={installingSkill}
                className="h-8 border-rose-200 text-xs text-rose-600 hover:bg-rose-50 dark:border-rose-900 dark:text-rose-400 cursor-pointer"
                onClick={() => setConfirmUninstallSkill(true)}
              >
                卸载个人安装
              </Button>
            )}
            {mode === 'edit-skill' && asset?.install?.enabled && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="h-8 text-xs cursor-pointer"
                onClick={() =>
                  void downloadWithAuth(
                    `/api/extensions/skill-packages/${encodeURIComponent(asset.id)}/export`,
                    `${asset.name}.zip`,
                  ).catch((err) => showToast({ type: 'error', message: String(err?.message || err) }))
                }
              >
                <Download className="mr-1 h-3.5 w-3.5" />
                导出 ZIP
              </Button>
            )}
            {isStdioAsset && asset && (
              <button
                type="button"
                onClick={() => onOpenLegacyAdvanced({ tab: 'mcp', connectionId: asset.id })}
                className="inline-flex items-center gap-1 rounded-lg border border-slate-200 px-2.5 py-1.5 text-[11px] text-slate-600 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800 cursor-pointer"
              >
                <span>管理运行时版本</span>
                <ExternalLink className="h-3 w-3" />
              </button>
            )}
            <button
              type="button"
              aria-label="关闭"
              onClick={requestClose}
              className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-600 dark:hover:bg-slate-800 cursor-pointer"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </header>

        {/* Step Bar for edit-mcp */}
        {mode === 'edit-mcp' && (
          <div className="flex shrink-0 items-center gap-2 border-b border-slate-200 bg-slate-50/70 px-5 py-2.5 text-xs dark:border-slate-800 dark:bg-slate-950/60">
            <button
              type="button"
              onClick={() => setStep(1)}
              className={`inline-flex items-center gap-1.5 rounded-full px-3 py-1 font-medium cursor-pointer ${
                step === 1 ? 'bg-blue-600 text-white' : 'bg-white text-slate-600 dark:bg-slate-900 dark:text-slate-300'
              }`}
            >
              <span className="inline-flex h-4 w-4 items-center justify-center rounded-full bg-white/20 text-[10px]">
                {step > 1 ? <Check className="h-2.5 w-2.5" /> : '1'}
              </span>
              连接与认证
            </button>
            <ChevronRight className="h-3.5 w-3.5 text-slate-400" />
            <button
              type="button"
              onClick={() => setStep(2)}
              className={`inline-flex items-center gap-1.5 rounded-full px-3 py-1 font-medium cursor-pointer ${
                step === 2 ? 'bg-blue-600 text-white' : 'bg-white text-slate-600 dark:bg-slate-900 dark:text-slate-300'
              }`}
            >
              <span className="inline-flex h-4 w-4 items-center justify-center rounded-full bg-white/20 text-[10px]">2</span>
              工具权限与使用说明
            </button>
          </div>
        )}

        {/* Add Skill Mode Tabs */}
        {mode === 'add-skill' && (
          <div className="flex shrink-0 gap-1 border-b border-slate-200 bg-slate-50/70 px-5 py-2 text-xs dark:border-slate-800 dark:bg-slate-950/60">
            <button
              type="button"
              onClick={() => setAddSkillTab('upload')}
              className={`rounded-lg px-3 py-1.5 font-medium cursor-pointer ${
                addSkillTab === 'upload' ? 'bg-white text-blue-600 shadow-2xs dark:bg-slate-800 dark:text-blue-400' : 'text-slate-500'
              }`}
            >
              上传 ZIP 包
            </button>
            <button
              type="button"
              onClick={() => setAddSkillTab('markdown')}
              className={`rounded-lg px-3 py-1.5 font-medium cursor-pointer ${
                addSkillTab === 'markdown' ? 'bg-white text-blue-600 shadow-2xs dark:bg-slate-800 dark:text-blue-400' : 'text-slate-500'
              }`}
            >
              在线编写 SKILL.md
            </button>
          </div>
        )}

        {/* Edit Skill Mode Tabs */}
        {mode === 'edit-skill' && asset && (
          <div className="flex shrink-0 flex-wrap gap-1 border-b border-slate-200 bg-slate-50/70 px-5 py-2 text-xs dark:border-slate-800 dark:bg-slate-950/60">
            {([
              ['overview', '版本与文件'],
              ...(canEditSkill ? ([['edit-md', '编辑 SKILL.md'], ['upload-zip', '上传新版本 ZIP']] as const) : []),
              ['env', '环境变量'],
            ] as const).map(([key, label]) => (
              <button
                key={key}
                type="button"
                onClick={() => setEditSkillTab(key)}
                className={`rounded-lg px-3 py-1.5 font-medium cursor-pointer ${
                  editSkillTab === key
                    ? 'bg-white text-blue-600 shadow-2xs dark:bg-slate-800 dark:text-blue-400'
                    : 'text-slate-500 hover:text-slate-800 dark:hover:text-slate-200'
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        )}

        {/* Body */}
        <div className="flex-1 overflow-y-auto p-5 space-y-4">
          {(mode === 'add-mcp' || (mode === 'edit-mcp' && step === 1)) && (
            <div className="space-y-4 text-xs">
              {isTemplateClonedMcp && (
                <div className="rounded-xl border border-blue-200 bg-blue-50/70 px-3.5 py-2.5 text-[11px] text-blue-800 dark:border-blue-900 dark:bg-blue-950/30 dark:text-blue-200">
                  此连接创建自管理员共享模板：连接地址与认证定义已锁定为只读，如需修改请新建独立个人连接；你仍可填写个人凭据及使用说明。
                </div>
              )}
              {isSharedAsset && !canManageTemplates && (
                <div className="rounded-xl border border-amber-200 bg-amber-50/70 px-3.5 py-2.5 text-[11px] text-amber-800 dark:border-amber-900 dark:bg-amber-950/30 dark:text-amber-200">
                  这是只读共享模板。点击右上角「创建个人连接」后，即可填写个人凭据并同步工具目录。
                </div>
              )}
              {/* Collapsible JSON Quick Parse */}
              {!isStdioAsset && canEditMcpDefinition && (
                <div className="rounded-xl border border-slate-200 dark:border-slate-800">
                  <button
                    type="button"
                    onClick={() => setShowJsonQuickFill((v) => !v)}
                    className="flex w-full items-center justify-between px-3 py-2 text-left text-xs font-medium text-slate-600 hover:text-slate-900 dark:text-slate-300 dark:hover:text-slate-100 cursor-pointer"
                  >
                    <span className="flex items-center gap-1.5">
                      <Code2 className="h-3.5 w-3.5 text-blue-500" />
                      从 JSON 配置快速解析回填（mcpServers）
                    </span>
                    {showJsonQuickFill ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
                  </button>
                  {showJsonQuickFill && (
                    <div className="space-y-2 border-t border-slate-100 p-3 dark:border-slate-800">
                      <textarea
                        rows={4}
                        className={TEXTAREA + ' font-mono'}
                        value={quickJsonText}
                        onChange={(e) => setQuickJsonText(e.target.value)}
                        placeholder={'{\n  "mcpServers": {\n    "my-server": {\n      "url": "https://example.com/mcp",\n      "headers": { "Authorization": "Bearer ..." }\n    }\n  }\n}'}
                      />
                      {quickJsonError && <p className="text-[11px] text-rose-600">{quickJsonError}</p>}
                      <div className="flex justify-end">
                        <Button type="button" size="sm" variant="outline" onClick={applyQuickJson} className="h-7 text-[11px] cursor-pointer">
                          解析并回填表单
                        </Button>
                      </div>
                    </div>
                  )}
                </div>
              )}

              <label className="block space-y-1">
                <span className="font-medium text-slate-700 dark:text-slate-300">服务名称</span>
                <input className={INPUT} disabled={!canEditMcpDefinition} placeholder="例如：订单查询 MCP" value={name} onChange={(e) => setName(e.target.value)} />
              </label>

              {isStdioAsset ? (
                <div className="flex items-start gap-2.5 rounded-xl border border-slate-200 bg-slate-50 px-3.5 py-3 text-xs text-slate-600 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-300">
                  <Terminal className="mt-0.5 h-4 w-4 shrink-0 text-purple-500" />
                  <div className="space-y-1">
                    <div className="font-semibold text-slate-800 dark:text-slate-100">本地容器运行时 (stdio)</div>
                    <p className="text-[11px] text-slate-500">
                      此服务通过容器进程启动，无需填写 URL。如需管理运行版本或环境变量凭据，请点击右上角「管理运行时版本」。
                    </p>
                  </div>
                </div>
              ) : (
                <>
                  <div className="space-y-1.5">
                    <span className="font-medium text-slate-700 dark:text-slate-300">传输协议</span>
                    <div className="flex gap-1 rounded-lg bg-slate-100 p-1 w-fit dark:bg-slate-800/80" role="radiogroup">
                      {([
                        ['streamable-http', 'Streamable HTTP（推荐）'],
                        ['sse', 'SSE（兼容旧服务）'],
                      ] as const).map(([val, label]) => (
                        <button
                          key={val}
                          type="button"
                          role="radio"
                          aria-checked={transport === val}
                          disabled={!canEditMcpDefinition}
                          onClick={() => canEditMcpDefinition && setTransport(val)}
                          className={`rounded-md px-3 py-1 text-[11px] font-medium disabled:opacity-60 cursor-pointer disabled:cursor-default ${
                            transport === val
                              ? 'bg-white text-blue-600 shadow-2xs dark:bg-slate-900 dark:text-blue-400'
                              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400'
                          }`}
                        >
                          {label}
                        </button>
                      ))}
                    </div>
                  </div>

                  <label className="block space-y-1">
                    <span className="font-medium text-slate-700 dark:text-slate-300">服务地址 (URL)</span>
                    <input className={INPUT} disabled={!canEditMcpDefinition} placeholder="https://service.example.com/mcp" value={url} onChange={(e) => setUrl(e.target.value)} />
                  </label>

                  <McpAuthSection
                    authType={authType}
                    onChangeAuthType={setAuthType}
                    apiKeyHeader={apiKeyHeader}
                    onChangeApiKeyHeader={setApiKeyHeader}
                    secretValue={secretValue}
                    onChangeSecretValue={setSecretValue}
                    customHeaders={customHeaders}
                    onChangeCustomHeaders={setCustomHeaders}
                    dynamicHeaders={dynamicHeaders}
                    onChangeDynamicHeaders={setDynamicHeaders}
                    oauthScopes={oauthScopes}
                    onChangeOauthScopes={setOauthScopes}
                    oauthClientId={oauthClientId}
                    onChangeOauthClientId={setOauthClientId}
                    oauthClientSecret={oauthClientSecret}
                    onChangeOauthClientSecret={setOauthClientSecret}
                    oauthIssuer={oauthIssuer}
                    onChangeOauthIssuer={setOauthIssuer}
                    oauthClientMetadataUrl={oauthClientMetadataUrl}
                    onChangeOauthClientMetadataUrl={setOauthClientMetadataUrl}
                    tokenEndpointAuthMethod={tokenEndpointAuthMethod}
                    onChangeTokenEndpointAuthMethod={setTokenEndpointAuthMethod}
                    jwtAlgorithm={jwtAlgorithm}
                    onChangeJwtAlgorithm={setJwtAlgorithm}
                    jwtKeyId={jwtKeyId}
                    onChangeJwtKeyId={setJwtKeyId}
                    privateKeyValue={privateKeyValue}
                    onChangePrivateKeyValue={setPrivateKeyValue}
                    idpIssuer={idpIssuer}
                    onChangeIdpIssuer={setIdpIssuer}
                    idpClientId={idpClientId}
                    onChangeIdpClientId={setIdpClientId}
                    idpClientSecret={idpClientSecret}
                    onChangeIdpClientSecret={setIdpClientSecret}
                    idpSubjectToken={idpSubjectToken}
                    onChangeIdpSubjectToken={setIdpSubjectToken}
                    idpTokenAuthMethod={idpTokenAuthMethod}
                    onChangeIdpTokenAuthMethod={setIdpTokenAuthMethod}
                    subjectTokenType={subjectTokenType}
                    onChangeSubjectTokenType={setSubjectTokenType}
                    asset={asset}
                    disabled={!canEditMcpDefinition}
                    secretAvailable={secretsAvailable}
                    oauthStatus={oauthStatus}
                    oauthBusy={oauthBusy || saving}
                    oauthLink={oauthLink}
                    savingCredentials={savingCredentialsOnly}
                    onStartOAuth={() => void handleStartOAuth()}
                    onRevokeOAuth={() => void handleRevokeOAuth()}
                    onRefreshOAuthStatus={asset?.owned ? () => void loadOAuthStatus(asset.id, asset.version) : undefined}
                    onClearCredential={asset?.owned ? (field) => void handleClearCredential(field) : undefined}
                    onSaveCredentials={asset?.owned ? handleSaveCredentialsOnly : undefined}
                  />
                </>
              )}

              <label className="block space-y-1">
                <span className="font-medium text-slate-700 dark:text-slate-300">用途简介（可选）</span>
                <input className={INPUT} disabled={!canEditMcpDefinition} value={description} onChange={(e) => setDescription(e.target.value)} placeholder="简短描述此 MCP 服务的作用" />
              </label>

              {canManageTemplates && mode === 'add-mcp' && (
                <label className="flex items-center gap-2 text-xs text-slate-600 dark:text-slate-300 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={createShared}
                    onChange={(e) => setCreateShared(e.target.checked)}
                    className="h-4 w-4 rounded accent-blue-600"
                  />
                  <span>保存为共享连接模板（供所有成员创建个人连接）</span>
                </label>
              )}

              <div className="rounded-xl border border-slate-200 dark:border-slate-800">
                <button
                  type="button"
                  onClick={() => setShowAdvanced((v) => !v)}
                  className="flex w-full items-center justify-between px-3 py-2.5 text-left text-xs font-medium text-slate-600 dark:text-slate-300 cursor-pointer"
                >
                  <span>高级超时、并发与熔断参数</span>
                  {showAdvanced ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
                </button>
                {showAdvanced && (
                  <div className="grid grid-cols-2 gap-3 border-t border-slate-100 p-3 sm:grid-cols-3 dark:border-slate-800">
                    <label className="space-y-1">
                      <span className="text-slate-500">连接超时（秒）</span>
                      <input type="number" min={1} max={120} className={INPUT} value={connectTimeout} onChange={(e) => setConnectTimeout(Number(e.target.value))} />
                    </label>
                    <label className="space-y-1">
                      <span className="text-slate-500">调用超时（秒）</span>
                      <input type="number" min={1} max={300} className={INPUT} value={callTimeout} onChange={(e) => setCallTimeout(Number(e.target.value))} />
                    </label>
                    <label className="space-y-1">
                      <span className="text-slate-500">最大并发 (1-4)</span>
                      <input type="number" min={1} max={4} className={INPUT} value={maxConcurrency} onChange={(e) => setMaxConcurrency(Number(e.target.value))} />
                    </label>
                    <label className="space-y-1">
                      <span className="text-slate-500">熔断阈值（次）</span>
                      <input type="number" min={1} max={10} className={INPUT} value={failureThreshold} onChange={(e) => setFailureThreshold(Number(e.target.value))} />
                    </label>
                    <label className="space-y-1">
                      <span className="text-slate-500">恢复等待（秒）</span>
                      <input type="number" min={1} max={300} className={INPUT} value={recoveryTimeout} onChange={(e) => setRecoveryTimeout(Number(e.target.value))} />
                    </label>
                  </div>
                )}
              </div>

              {testResult && (
                <div
                  role="status"
                  className={`space-y-2 rounded-xl border px-3.5 py-2.5 text-xs ${
                    testResult.ok
                      ? 'border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-300'
                      : 'border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300'
                  }`}
                >
                  <p className="break-words">{testResult.message}</p>
                  {!testResult.ok && (
                    <div className="flex flex-wrap items-center gap-2">
                      {asset?.id && (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={diagnosing}
                          onClick={() => void handleDiagnoseFailure(testResult.message, 'test')}
                          className="h-7 gap-1 border-blue-200 bg-white text-[11px] text-blue-600 hover:bg-blue-50 dark:border-blue-800 dark:bg-slate-900 dark:text-blue-400 cursor-pointer"
                        >
                          {diagnosing ? <Loader2 className="h-3 w-3 animate-spin" /> : <Sparkles className="h-3 w-3" />}
                          <span>{diagnosing ? '诊断中…' : 'AI 一键诊断'}</span>
                        </Button>
                      )}
                      {isNetworkPolicyErrorMsg(testResult.message) && canManageTemplates && (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          className="h-7 text-[11px] cursor-pointer"
                          onClick={() => {
                            onClose()
                            if (typeof window !== 'undefined') window.location.hash = '#network-settings'
                          }}
                        >
                          前往网络访问配置内网例外 →
                        </Button>
                      )}
                    </div>
                  )}
                </div>
              )}
              {diagnosisResult && !testResult?.ok && (
                <div className="space-y-2 rounded-xl border border-blue-200 bg-blue-50/50 p-3.5 text-xs text-slate-700 dark:border-blue-800/80 dark:bg-blue-950/25 dark:text-slate-200">
                  <div className="flex items-center justify-between gap-2">
                    <span className="inline-flex items-center gap-1.5 font-semibold text-blue-700 dark:text-blue-300">
                      <Sparkles className="h-3.5 w-3.5" />
                      {diagnosisResult.source === 'llm' ? 'AI 连接诊断' : '智能排障建议'}
                    </span>
                    <button
                      type="button"
                      onClick={() => setDiagnosisResult(null)}
                      className="text-[10px] text-slate-400 hover:text-slate-600 cursor-pointer"
                    >
                      收起
                    </button>
                  </div>
                  <p className="font-medium leading-5">{diagnosisResult.diagnosis}</p>
                  {diagnosisResult.likely_causes.length > 0 && (
                    <div className="space-y-0.5 text-[11px]">
                      <div className="font-medium text-slate-600 dark:text-slate-300">可能原因：</div>
                      <ul className="list-disc space-y-0.5 pl-4 text-slate-600 dark:text-slate-300">
                        {diagnosisResult.likely_causes.map((c, i) => <li key={i}>{c}</li>)}
                      </ul>
                    </div>
                  )}
                  {diagnosisResult.suggested_actions.length > 0 && (
                    <div className="space-y-0.5 text-[11px]">
                      <div className="font-medium text-slate-600 dark:text-slate-300">建议操作：</div>
                      <ul className="list-disc space-y-0.5 pl-4 text-slate-600 dark:text-slate-300">
                        {diagnosisResult.suggested_actions.map((a, i) => <li key={i}>{a}</li>)}
                      </ul>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {mode === 'edit-mcp' && step === 2 && asset && (
            <div className="space-y-4 text-xs">
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-950/60">
                <div className="space-y-1">
                  <div className="flex flex-wrap items-center gap-2 font-semibold text-slate-800 dark:text-slate-100">
                    <span>
                      已发现 {tools.length} 个工具{catalogStale ? '（目录已过期，请重新同步）' : ''}
                    </span>
                    {catalogServer?.name && (
                      <span className="rounded bg-white px-1.5 py-0.5 font-mono text-[10px] font-normal text-slate-600 border border-slate-200 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300">
                        {catalogServer.name}
                        {catalogServer.version ? ` v${catalogServer.version}` : ''}
                      </span>
                    )}
                    {catalogInstructions && (
                      <button
                        type="button"
                        onClick={() => setShowServerDocs(true)}
                        className="rounded border border-blue-200 bg-blue-50 px-1.5 py-0.5 text-[10px] font-medium text-blue-700 hover:bg-blue-100 dark:border-blue-800 dark:bg-blue-950/50 dark:text-blue-300 cursor-pointer"
                      >
                        服务端文档
                      </button>
                    )}
                  </div>
                  <div className="text-[11px] text-slate-500">
                    {catalogSyncedAt
                      ? `上次同步：${new Date(typeof catalogSyncedAt === 'number' ? catalogSyncedAt * 1000 : catalogSyncedAt).toLocaleString()}`
                      : '尚未完成首次工具目录同步'}
                    {' · '}勾选启停与风险级别变更实时生效。
                  </div>
                </div>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={syncing}
                  onClick={() => void syncTools(asset)}
                  className="h-8 text-xs cursor-pointer"
                >
                  <RefreshCw className={`mr-1 h-3.5 w-3.5 ${syncing ? 'animate-spin' : ''}`} />
                  {syncing ? '同步中…' : '同步工具目录'}
                </Button>
              </div>
              {syncError && (
                <div className="space-y-2 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-rose-700 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-300">
                  <p className="break-words">{syncError}</p>
                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={diagnosing}
                      onClick={() => void handleDiagnoseFailure(syncError, 'sync')}
                      className="h-7 gap-1 border-blue-200 bg-white text-[11px] text-blue-600 hover:bg-blue-50 dark:border-blue-800 dark:bg-slate-900 dark:text-blue-400 cursor-pointer"
                    >
                      {diagnosing ? <Loader2 className="h-3 w-3 animate-spin" /> : <Sparkles className="h-3 w-3" />}
                      <span>{diagnosing ? '诊断中…' : 'AI 一键诊断'}</span>
                    </Button>
                    {isNetworkPolicyErrorMsg(syncError) && canManageTemplates && (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="h-7 text-[11px] cursor-pointer"
                        onClick={() => {
                          onClose()
                          if (typeof window !== 'undefined') window.location.hash = '#network-settings'
                        }}
                      >
                        前往网络访问配置内网例外 →
                      </Button>
                    )}
                  </div>
                </div>
              )}
              {diagnosisResult && syncError && (
                <div className="space-y-2 rounded-xl border border-blue-200 bg-blue-50/50 p-3.5 text-xs text-slate-700 dark:border-blue-800/80 dark:bg-blue-950/25 dark:text-slate-200">
                  <div className="flex items-center justify-between gap-2">
                    <span className="inline-flex items-center gap-1.5 font-semibold text-blue-700 dark:text-blue-300">
                      <Sparkles className="h-3.5 w-3.5" />
                      {diagnosisResult.source === 'llm' ? 'AI 连接诊断' : '智能排障建议'}
                    </span>
                    <button
                      type="button"
                      onClick={() => setDiagnosisResult(null)}
                      className="text-[10px] text-slate-400 hover:text-slate-600 cursor-pointer"
                    >
                      收起
                    </button>
                  </div>
                  <p className="font-medium leading-5">{diagnosisResult.diagnosis}</p>
                  {diagnosisResult.likely_causes.length > 0 && (
                    <ul className="list-disc space-y-0.5 pl-4 text-[11px] text-slate-600 dark:text-slate-300">
                      {diagnosisResult.likely_causes.map((c, i) => <li key={i}>{c}</li>)}
                    </ul>
                  )}
                  {diagnosisResult.suggested_actions.length > 0 && (
                    <ul className="list-disc space-y-0.5 pl-4 text-[11px] text-slate-600 dark:text-slate-300">
                      {diagnosisResult.suggested_actions.map((a, i) => <li key={i}>{a}</li>)}
                    </ul>
                  )}
                </div>
              )}
              {oauthLink && (
                <p className="rounded-lg border border-blue-200 bg-blue-50 px-3 py-2 text-blue-700 dark:border-blue-800 dark:bg-blue-950/40 dark:text-blue-300">
                  请先点击{' '}
                  <a href={oauthLink} target="_blank" rel="noopener noreferrer" className="font-semibold underline">
                    完成 OAuth 授权
                  </a>
                  ，再返回点击同步工具目录。
                </p>
              )}
              {asset.owned && asset.enabled && (
                <div className="space-y-2 rounded-xl border border-slate-200 bg-white p-3 dark:border-slate-800 dark:bg-slate-900">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-semibold text-slate-800 dark:text-slate-100">
                      一键挂载到智能体（即刻可用）
                    </span>
                    <span className="text-[10px] text-slate-400">
                      点击助手名称即可挂载 / 解除挂载
                    </span>
                  </div>
                  {loadingMountBots ? (
                    <div className="flex items-center gap-1.5 text-[11px] text-slate-400">
                      <Loader2 className="h-3 w-3 animate-spin" />
                      正在加载智能体列表…
                    </div>
                  ) : mountBots.length === 0 ? (
                    <p className="text-[11px] text-slate-400">暂无可挂载的智能体。</p>
                  ) : (
                    <div className="flex flex-wrap gap-1.5">
                      {mountBots.map((b) => (
                        <button
                          key={b.id}
                          type="button"
                          disabled={mountingBotId === b.id}
                          onClick={() => void handleToggleMountBot(b.id, b.name, b.bound)}
                          className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-[11px] font-medium transition-colors disabled:opacity-50 cursor-pointer ${
                            b.bound
                              ? 'border-blue-500 bg-blue-50 text-blue-700 dark:border-blue-500 dark:bg-blue-950/50 dark:text-blue-300'
                              : 'border-slate-200 bg-slate-50 text-slate-600 hover:border-blue-300 hover:text-blue-600 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300'
                          }`}
                        >
                          {b.bound && <Check className="h-3 w-3" />}
                          <span>{b.name}</span>
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              )}
              <div className="space-y-1.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-semibold text-slate-800 dark:text-slate-100">给智能体的使用说明（推荐填写）</span>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={generatingUsage || tools.length === 0 || !asset.owned}
                    onClick={() => void handleGenerateUsage()}
                    className="h-7 px-2.5 text-[11px] text-blue-600 border-blue-200 hover:bg-blue-50 dark:border-blue-800 dark:text-blue-400 cursor-pointer"
                  >
                    {generatingUsage ? (
                      <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                    ) : (
                      <Sparkles className="mr-1 h-3 w-3" />
                    )}
                    {generatingUsage ? '生成中…' : 'AI 生成使用说明'}
                  </Button>
                </div>
                <textarea
                  rows={4}
                  disabled={!canEditMcp}
                  className={TEXTAREA}
                  value={usageInstructions}
                  onChange={(e) => setUsageInstructions(e.target.value)}
                  placeholder="例如：查订单前必须先调用 list_tenants；金额字段单位为分，回复前请换算为元。"
                />
              </div>
              {(tools.length > 0 || catalogResources.length > 0 || catalogResourceTemplates.length > 0 || catalogPrompts.length > 0) && (
                <McpToolList
                  tools={tools}
                  disabled={policySaving || catalogStale || !asset.owned || !asset.enabled}
                  hasOtherCapabilities={
                    catalogResources.length + catalogResourceTemplates.length + catalogPrompts.length > 0
                  }
                  scopeHint="勾选此连接许可使用的工具，关联它的智能体共用此许可。如需按单个智能体缩小工具范围，请在对应智能体的「扩展」抽屉操作。"
                  onPolicyChange={(tName, patch) => void updateSingleToolPolicy(tName, patch)}
                  onBatchPolicyChange={(tNames, patch) => void updateBatchToolPolicies(tNames, patch)}
                  onRevokeGrant={(tName) => void revokeToolApprovalGrant(tName)}
                />
              )}
              {(catalogResources.length > 0 || catalogResourceTemplates.length > 0 || catalogPrompts.length > 0) && (
                <details className="rounded-lg border border-slate-200 px-3 py-2 text-xs dark:border-slate-800">
                  <summary className="cursor-pointer font-medium text-slate-700 dark:text-slate-300">
                    已发现的资源与提示（资源 {catalogResources.length + catalogResourceTemplates.length} · 提示 {catalogPrompts.length}）
                  </summary>
                  <div className="mt-2 space-y-2 text-[11px] text-slate-600 dark:text-slate-400">
                    {catalogResources.length > 0 && (
                      <div>
                        <p className="font-medium text-slate-700 dark:text-slate-300">静态资源</p>
                        <ul className="mt-1 space-y-0.5 font-mono">
                          {catalogResources.map((item: any) => (
                            <li key={item.uri} className="break-all">{item.uri}{item.name ? ` · ${item.name}` : ''}</li>
                          ))}
                        </ul>
                      </div>
                    )}
                    {catalogResourceTemplates.length > 0 && (
                      <div>
                        <p className="font-medium text-slate-700 dark:text-slate-300">参数化资源模板</p>
                        <ul className="mt-1 space-y-0.5 font-mono">
                          {catalogResourceTemplates.map((item: any) => (
                            <li key={item.uriTemplate} className="break-all">{item.uriTemplate}{item.name ? ` · ${item.name}` : ''}</li>
                          ))}
                        </ul>
                      </div>
                    )}
                    {catalogPrompts.length > 0 && (
                      <div>
                        <p className="font-medium text-slate-700 dark:text-slate-300">提示模板</p>
                        <ul className="mt-1 space-y-0.5">
                          {catalogPrompts.map((item: any) => (
                            <li key={item.name} className="break-all">
                              <span className="font-mono">{item.name}</span>
                              {item.description ? ` — ${item.description}` : ''}
                            </li>
                          ))}
                        </ul>
                      </div>
                    )}
                  </div>
                </details>
              )}
            </div>
          )}

          {mode === 'add-skill' && addSkillTab === 'upload' && (
            <div className="space-y-3">
              <label
                onDragOver={(e) => {
                  e.preventDefault()
                  setIsDraggingZip(true)
                }}
                onDragLeave={() => setIsDraggingZip(false)}
                onDrop={(e) => {
                  e.preventDefault()
                  setIsDraggingZip(false)
                  const f = e.dataTransfer.files?.[0]
                  if (f && f.name.toLowerCase().endsWith('.zip')) {
                    void uploadSkillZip(f)
                  } else if (f) {
                    showToast({ type: 'error', message: '请上传 .zip 格式的技能包文件' })
                  }
                }}
                className={`flex min-h-[200px] flex-col items-center justify-center gap-2 rounded-2xl border-2 border-dashed p-6 text-center text-xs transition-colors cursor-pointer ${
                  isDraggingZip
                    ? 'border-blue-500 bg-blue-50/50 text-blue-600 dark:bg-blue-950/30'
                    : 'border-slate-200 bg-slate-50/70 text-slate-500 hover:border-blue-400 hover:text-blue-600 dark:border-slate-700 dark:bg-slate-950/40'
                }`}
              >
                {uploadingSkill ? (
                  <Loader2 className="h-6 w-6 animate-spin text-blue-500" />
                ) : (
                  <Upload className="h-6 w-6 text-slate-400" />
                )}
                <span className="text-sm font-semibold">点击或拖拽 .zip 技能包到此处</span>
                <span className="text-[11px] text-slate-400">需包含 SKILL.md，导入后会经过结构检查与安全扫描</span>
                <input
                  type="file"
                  accept=".zip"
                  className="sr-only"
                  disabled={uploadingSkill}
                  onChange={(e) => {
                    const f = e.target.files?.[0]
                    e.target.value = ''
                    if (f) void uploadSkillZip(f)
                  }}
                />
              </label>
              <label className="flex items-center gap-2 text-xs text-slate-600 dark:text-slate-300 cursor-pointer">
                <input
                  type="checkbox"
                  checked={autoInstallSkill}
                  onChange={(e) => setAutoInstallSkill(e.target.checked)}
                  className="h-4 w-4 rounded accent-blue-600"
                />
                <span>导入后自动安装并启用</span>
              </label>
            </div>
          )}

          {mode === 'add-skill' && addSkillTab === 'markdown' && (
            <div className="space-y-3">
              <p className="text-xs text-slate-500">保留顶部 frontmatter 中的 name / description，在下方编写技能指令。</p>
              <MarkdownEditor value={skillMd} onChange={setSkillMd} disabled={uploadingSkill} />
              <label className="flex items-center gap-2 text-xs text-slate-600 dark:text-slate-300 cursor-pointer">
                <input
                  type="checkbox"
                  checked={autoInstallSkill}
                  onChange={(e) => setAutoInstallSkill(e.target.checked)}
                  className="h-4 w-4 rounded accent-blue-600"
                />
                <span>保存后自动安装并启用</span>
              </label>
            </div>
          )}

          {mode === 'add-skill' && canManageTemplates && (
            <label className="flex items-center gap-2 text-xs text-slate-600 dark:text-slate-300 cursor-pointer">
              <input
                type="checkbox"
                checked={createShared}
                onChange={(e) => setCreateShared(e.target.checked)}
                className="h-4 w-4 rounded accent-blue-600"
              />
              <span>发布为共享技能包（管理员，可供全体成员安装）</span>
            </label>
          )}

          {mode === 'edit-skill' && asset && editSkillTab === 'overview' && (
            <>
              {versionsError && (
                <p role="alert" className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-300">
                  读取技能版本失败：{versionsError}
                </p>
              )}
              <SkillPackagePanel
                key={`${asset.id}:${asset.version}`}
                assetId={asset.id}
                versions={versions}
                installedVersion={asset.install?.version_id}
                enabled={asset.enabled}
                busy={archiving || uploadingSkill || installingSkill}
                runtimes={runtimes}
                onOpenWideFiles={(ver) => setWideFilesVersion(ver)}
                onArchive={canEditSkill ? (versionId) => setArchiveVersionId(versionId) : undefined}
                onInstall={async (versionId) => {
                  if (installingSkill) return
                  setInstallingSkill(true)
                  try {
                    await extRequest(`/skill-packages/${asset.id}/install`, {
                      method: 'POST',
                      headers: { 'Content-Type': 'application/json' },
                      body: JSON.stringify({ version_id: versionId, expected_generation: asset.install?.generation || 0 }),
                    })
                    showToast({ type: 'success', message: '已安装所选版本' })
                    await loadSkillVersions(asset.id)
                    await onChanged(asset.id)
                  } catch (err: any) {
                    showToast({ type: 'error', message: String(err?.message || err) })
                  } finally {
                    setInstallingSkill(false)
                  }
                }}
              />
            </>
          )}

          {mode === 'edit-skill' && asset && editSkillTab === 'env' && (
            <SkillEnvSection key={asset.id} assetId={asset.id} showToast={showToast} />
          )}

          {mode === 'edit-skill' && asset && canEditSkill && editSkillTab === 'edit-md' && (
            <div className="space-y-3">
              <p className="text-xs text-slate-500">
                保存后会发布新版本，并自动保留当前版本中的其他文件；frontmatter 中的 name 必须与「{asset.name}」保持一致。
              </p>
              {editSkillLoadError && (
                <p role="alert" className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-300">
                  {editSkillLoadError}
                </p>
              )}
              {loadingEditMd ? (
                <div className="flex items-center justify-center gap-2 py-12 text-xs text-slate-500">
                  <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
                  <span>正在加载最新 SKILL.md…</span>
                </div>
              ) : (
                <MarkdownEditor value={editSkillMd} onChange={setEditSkillMd} disabled={uploadingSkill || Boolean(editSkillLoadError)} />
              )}
              <label className="flex items-center gap-2 text-xs text-slate-600 dark:text-slate-300 cursor-pointer">
                <input
                  type="checkbox"
                  checked={autoInstallSkill}
                  onChange={(e) => setAutoInstallSkill(e.target.checked)}
                  className="h-4 w-4 rounded accent-blue-600"
                />
                <span>发布新版本后自动安装并启用</span>
              </label>
            </div>
          )}

          {mode === 'edit-skill' && asset && canEditSkill && editSkillTab === 'upload-zip' && (
            <div className="space-y-3">
              <label
                onDragOver={(e) => {
                  e.preventDefault()
                  setIsDraggingZip(true)
                }}
                onDragLeave={() => setIsDraggingZip(false)}
                onDrop={(e) => {
                  e.preventDefault()
                  setIsDraggingZip(false)
                  const f = e.dataTransfer.files?.[0]
                  if (f && f.name.toLowerCase().endsWith('.zip')) {
                    void uploadSkillUpgradeZip(f)
                  } else if (f) {
                    showToast({ type: 'error', message: '请上传 .zip 格式的技能包文件' })
                  }
                }}
                className={`flex min-h-[200px] flex-col items-center justify-center gap-2 rounded-2xl border-2 border-dashed p-6 text-center text-xs transition-colors cursor-pointer ${
                  isDraggingZip
                    ? 'border-blue-500 bg-blue-50/50 text-blue-600 dark:bg-blue-950/30'
                    : 'border-slate-200 bg-slate-50/70 text-slate-500 hover:border-blue-400 hover:text-blue-600 dark:border-slate-700 dark:bg-slate-950/40'
                }`}
              >
                {uploadingSkill ? (
                  <Loader2 className="h-6 w-6 animate-spin text-blue-500" />
                ) : (
                  <Upload className="h-6 w-6 text-slate-400" />
                )}
                <span className="text-sm font-semibold">点击或拖拽新版本 .zip 技能包到此处</span>
                <span className="text-[11px] text-slate-400">
                  新包中 SKILL.md 的 name 必须与「{asset.name}」一致，导入后会经过结构检查与安全扫描
                </span>
                <input
                  type="file"
                  accept=".zip"
                  className="sr-only"
                  disabled={uploadingSkill}
                  onChange={(e) => {
                    const f = e.target.files?.[0]
                    e.target.value = ''
                    if (f) void uploadSkillUpgradeZip(f)
                  }}
                />
              </label>
              <label className="flex items-center gap-2 text-xs text-slate-600 dark:text-slate-300 cursor-pointer">
                <input
                  type="checkbox"
                  checked={autoInstallSkill}
                  onChange={(e) => setAutoInstallSkill(e.target.checked)}
                  className="h-4 w-4 rounded accent-blue-600"
                />
                <span>上传后自动安装并启用新版本</span>
              </label>
            </div>
          )}
        </div>

        {/* Footer */}
        <footer className="flex shrink-0 items-center justify-end gap-2 border-t border-slate-200 px-5 py-3 dark:border-slate-800">
          <Button type="button" variant="outline" size="sm" onClick={requestClose}>
            关闭
          </Button>
          {(mode === 'add-mcp' || mode === 'edit-mcp') && (
            <>
              {mode === 'edit-mcp' && step === 2 && (
                <Button type="button" variant="outline" size="sm" disabled={saving} onClick={() => setStep(1)}>
                  上一步
                </Button>
              )}
              {(mode === 'add-mcp' || step === 1) && (
                <>
                  {(!asset || asset.owned) && (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={testing || saving || oauthBusy}
                      onClick={() => void handleTestConnection()}
                      className="cursor-pointer"
                    >
                      {testing ? (
                        <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
                      ) : (
                        <PlugZap className="mr-1 h-3.5 w-3.5" />
                      )}
                      {testing ? '测试中…' : '测试连接'}
                    </Button>
                  )}
                  {canEditMcp && (
                    <Button
                      type="button"
                      size="sm"
                      disabled={saving || testing}
                      onClick={() => void saveMcp(true)}
                      className="bg-blue-600 text-white hover:bg-blue-500 cursor-pointer"
                    >
                      {saving ? '保存中…' : mode === 'add-mcp' ? '创建并下一步' : '保存并下一步'}
                    </Button>
                  )}
                </>
              )}
              {mode === 'edit-mcp' && step === 2 && canEditMcp && (
                <Button
                  type="button"
                  size="sm"
                  disabled={saving}
                  onClick={() => void saveMcp(false)}
                  className="bg-blue-600 text-white hover:bg-blue-500 cursor-pointer"
                >
                  {saving ? '保存中…' : '保存使用说明'}
                </Button>
              )}
            </>
          )}
          {mode === 'add-skill' && addSkillTab === 'markdown' && (
            <Button
              type="button"
              size="sm"
              disabled={uploadingSkill}
              onClick={() => void saveSkillMarkdown()}
              className="bg-blue-600 text-white hover:bg-blue-500 cursor-pointer"
            >
              {uploadingSkill ? '保存中…' : '保存技能包'}
            </Button>
          )}
          {mode === 'edit-skill' && canEditSkill && editSkillTab === 'edit-md' && (
            <Button
              type="button"
              size="sm"
              disabled={uploadingSkill || loadingEditMd || Boolean(editSkillLoadError)}
              onClick={() => void saveEditedSkillMarkdown()}
              className="bg-blue-600 text-white hover:bg-blue-500 cursor-pointer"
            >
              {uploadingSkill ? '发布中…' : '保存并发布新版本'}
            </Button>
          )}
        </footer>
      </div>

      {showServerDocs && (
        <div
          className="fixed inset-0 z-[70] flex items-center justify-center bg-slate-900/40 p-4 backdrop-blur-[1px]"
          onClick={() => setShowServerDocs(false)}
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-label="MCP 服务端文档"
            className="flex max-h-[80vh] w-full max-w-xl flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xl dark:border-slate-700 dark:bg-slate-900"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between gap-2 border-b border-slate-200 px-4 py-3 dark:border-slate-800">
              <div>
                <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                  服务端文档 · {catalogServer?.name || asset?.name}
                  {catalogServer?.version ? ` v${catalogServer.version}` : ''}
                </h3>
                <p className="text-[11px] text-slate-500">远端 MCP 服务声明的说明文本（仅作参考数据，不授予权限）</p>
              </div>
              <button
                type="button"
                aria-label="关闭服务端文档"
                onClick={() => setShowServerDocs(false)}
                className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 cursor-pointer"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <pre className="flex-1 overflow-y-auto whitespace-pre-wrap break-words p-4 font-sans text-xs leading-6 text-slate-700 dark:text-slate-200">
              {catalogInstructions}
            </pre>
            <div className="flex justify-end border-t border-slate-200 px-4 py-2.5 dark:border-slate-800">
              <Button type="button" size="sm" variant="outline" onClick={() => setShowServerDocs(false)}>
                关闭
              </Button>
            </div>
          </div>
        </div>
      )}
      <SkillFilesDrawer
        open={Boolean(wideFilesVersion && asset)}
        asset={asset}
        initialVersion={wideFilesVersion}
        onClose={() => setWideFilesVersion(null)}
      />
      {archiveVersionId && (
        <ConfirmationDialog
          title="归档此历史版本？"
          description="仅可归档非最新、未被安装及运行任务固定的版本。归档后无法恢复。"
          confirmLabel="归档版本"
          destructive
          onCancel={() => setArchiveVersionId(null)}
          onConfirm={() => void handleConfirmArchive()}
        />
      )}
      {confirmUninstallSkill && asset && (
        <ConfirmationDialog
          title={`卸载「${asset.name}」的个人安装？`}
          description="卸载后将移除此技能包在所有智能体中的个人关联；技能包和历史版本仍会保留，可随时重新安装。"
          confirmLabel="确认卸载"
          destructive
          onCancel={() => setConfirmUninstallSkill(false)}
          onConfirm={() => void handleUninstallSkill()}
        />
      )}
      {pendingSecretWipe && (
        <ConfirmationDialog
          title="保存连接更改将清除已保存凭据"
          description="你修改了与认证或地址相关的关键字段，服务端出于安全保护会清空该连接下全部已加密保存的凭据/令牌。确认继续保存吗？"
          confirmLabel="确认清除并保存"
          destructive
          onCancel={() => setPendingSecretWipe(false)}
          onConfirm={() => {
            setPendingSecretWipe(false)
            void saveMcp(pendingGoStep2, true)
          }}
        />
      )}
      {confirmCloseDirty && (
        <ConfirmationDialog
          title="放弃未保存的更改？"
          description="当前抽屉内有尚未保存的编辑内容，关闭后将会丢失。"
          confirmLabel="放弃并关闭"
          destructive
          onCancel={() => setConfirmCloseDirty(false)}
          onConfirm={() => {
            setConfirmCloseDirty(false)
            onClose()
          }}
        />
      )}
    </div>
  )
}
