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
import { downloadWithAuth } from '@/lib/auth'
import { parseMcpJsonConfig } from '@/lib/mcp-json-parser'
import { McpToolList, type McpTool, type ToolPolicy } from '../agent/McpToolList'
import { SkillPackagePanel } from '../agent/SkillPackagePanel'
import {
  McpAuthSection,
  type CustomHeaderRow,
  type McpAuthType,
  type OAuthStatusState,
} from './McpAuthSection'
import { type ExtAsset, extRequest } from './types'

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

interface Props {
  open: boolean
  mode: 'add-mcp' | 'edit-mcp' | 'add-skill' | 'edit-skill'
  asset: ExtAsset | null
  initialStep?: 1 | 2
  canManageTemplates?: boolean
  onClose: () => void
  onChanged: (focusAssetId?: string, nextStep?: 1 | 2) => Promise<void>
  onOpenLegacyAdvanced: (opts: { tab: 'mcp' | 'skill_package'; connectionId?: string; packageId?: string }) => void
  showToast: (toast: { type: 'success' | 'error' | 'info'; message: string }) => void
}

export const ExtensionDrawer: React.FC<Props> = ({
  open,
  mode,
  asset,
  initialStep = 1,
  canManageTemplates = false,
  onClose,
  onChanged,
  onOpenLegacyAdvanced,
  showToast,
}) => {
  const [addSkillTab, setAddSkillTab] = useState<'upload' | 'markdown'>('upload')
  const [editSkillTab, setEditSkillTab] = useState<'overview' | 'edit-md' | 'upload-zip'>('overview')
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
  const [tools, setTools] = useState<McpTool[]>([])
  const [catalogStale, setCatalogStale] = useState(false)
  const [versions, setVersions] = useState<any[]>([])
  const [runtimes, setRuntimes] = useState<any>(null)
  const [skillMd, setSkillMd] = useState(NEW_SKILL)
  const [editSkillMd, setEditSkillMd] = useState('')
  const [loadingEditMd, setLoadingEditMd] = useState(false)
  const [editSkillLoadedVersionId, setEditSkillLoadedVersionId] = useState('')
  const [autoInstallSkill, setAutoInstallSkill] = useState(true)
  const [uploadingSkill, setUploadingSkill] = useState(false)
  const [isDraggingZip, setIsDraggingZip] = useState(false)
  const [archiveVersionId, setArchiveVersionId] = useState<string | null>(null)
  const [archiving, setArchiving] = useState(false)

  const autoSyncedAssetRef = useRef<string>('')
  const prevAssetIdRef = useRef<string | null>(null)
  const isStdioAsset = mode === 'edit-mcp' && asset?.config?.transport === 'stdio'
  const canEditSkill =
    mode === 'edit-skill' &&
    Boolean(asset && (asset.owned || (asset.visibility === 'shared' && canManageTemplates)))

  const loadSkillVersions = useCallback(async (assetId: string) => {
    try {
      const res = await extRequest<{ versions: any[] }>(`/skill-packages/${assetId}/versions`, {
        cache: 'no-store',
      })
      const list = Array.isArray(res?.versions) ? res.versions : []
      setVersions(list)
      return list
    } catch {
      setVersions([])
      return []
    }
  }, [])

  const loadOAuthStatus = useCallback(async (assetId: string) => {
    try {
      const st = await extRequest<OAuthStatusState>(`/mcp/${assetId}/oauth/status`, { cache: 'no-store' })
      setOauthStatus(st)
    } catch {
      setOauthStatus(null)
    }
  }, [])

  const loadCatalog = useCallback(async (assetId: string) => {
    try {
      const cat = await extRequest<{ stale: boolean; catalog: { tools: McpTool[] } | null }>(
        `/mcp/${assetId}/catalog`,
        { cache: 'no-store' },
      )
      setCatalogStale(Boolean(cat?.stale))
      setTools(Array.isArray(cat?.catalog?.tools) ? cat.catalog.tools : [])
      return cat
    } catch {
      setTools([])
      return null
    }
  }, [])

  useEffect(() => {
    if (!open) {
      prevAssetIdRef.current = null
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

    if (mode === 'edit-mcp' && asset) {
      const cfg = asset.config || {}
      setName(asset.name)
      setTransport(cfg.transport === 'sse' ? 'sse' : 'streamable-http')
      setUrl(String(cfg.url || ''))
      const rawAuth = String(cfg.auth_type || 'none')
      setAuthType((ALL_AUTH_TYPES.has(rawAuth) ? rawAuth : 'none') as McpAuthType)
      setApiKeyHeader(String(cfg.api_key_header || 'X-API-Key'))
      const headerNames: string[] = Array.isArray(cfg.secret_header_names) ? cfg.secret_header_names : []
      setCustomHeaders(
        headerNames.map((h) => ({
          key: String(h),
          value: '',
          configured: Boolean(asset.credentials?.[`header.${h}`]?.configured),
        })),
      )
      setOauthScopes(Array.isArray(cfg.scopes) ? cfg.scopes.join(' ') : '')
      setOauthClientId(String(cfg.client_id || ''))
      setOauthIssuer(String(cfg.oauth_issuer || ''))
      setOauthClientMetadataUrl(String(cfg.client_metadata_url || ''))
      setTokenEndpointAuthMethod(
        cfg.token_endpoint_auth_method === 'client_secret_basic' || cfg.token_endpoint_auth_method === 'client_secret_post'
          ? cfg.token_endpoint_auth_method
          : 'client_secret_post',
      )
      setJwtAlgorithm(cfg.jwt_algorithm === 'ES256' ? 'ES256' : 'RS256')
      setJwtKeyId(String(cfg.jwt_key_id || ''))
      setIdpIssuer(String(cfg.idp_issuer || ''))
      setIdpClientId(String(cfg.idp_client_id || ''))
      setIdpTokenAuthMethod(cfg.idp_token_auth_method === 'client_secret_basic' ? 'client_secret_basic' : 'client_secret_post')
      setSubjectTokenType(
        cfg.subject_token_type === 'urn:ietf:params:oauth:token-type:access_token'
          ? 'urn:ietf:params:oauth:token-type:access_token'
          : 'urn:ietf:params:oauth:token-type:id_token',
      )
      setDescription(String(cfg.description || ''))
      setUsageInstructions(String(cfg.usage_instructions || ''))
      setConnectTimeout(Number(cfg.connect_timeout || 15))
      setCallTimeout(Number(cfg.call_timeout || 60))
      setMaxConcurrency(Number(cfg.max_concurrency || 2))
      setFailureThreshold(Number(cfg.failure_threshold || 3))
      setRecoveryTimeout(Number(cfg.recovery_timeout || 30))
      void loadCatalog(asset.id)
      if (rawAuth === 'oauth') {
        void loadOAuthStatus(asset.id)
      }
    } else if (mode === 'add-mcp') {
      setName('')
      setTransport('streamable-http')
      setUrl('')
      setAuthType('none')
      setApiKeyHeader('X-API-Key')
      setCustomHeaders([])
      setOauthScopes('')
      setOauthClientId('')
      setOauthIssuer('')
      setOauthClientMetadataUrl('')
      setTokenEndpointAuthMethod('client_secret_post')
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
      autoSyncedAssetRef.current = ''
    } else if (mode === 'edit-skill' && asset) {
      setEditSkillTab('overview')
      setEditSkillMd('')
      setEditSkillLoadedVersionId('')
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

  useEffect(() => {
    if (!open || mode !== 'edit-skill' || editSkillTab !== 'edit-md' || !asset) return
    const latestVersionId = versions[0]?.id
    if (!latestVersionId || editSkillLoadedVersionId === latestVersionId) return
    let active = true
    setLoadingEditMd(true)
    const params = new URLSearchParams({ path: 'SKILL.md' }).toString()
    void extRequest<{ text?: string | null }>(
      `/skill-packages/${encodeURIComponent(asset.id)}/versions/${encodeURIComponent(latestVersionId)}/resources?${params}`,
      { cache: 'no-store' },
    )
      .then((res) => {
        if (!active) return
        setEditSkillMd(res?.text || '')
        setEditSkillLoadedVersionId(latestVersionId)
      })
      .catch((err: any) => {
        if (!active) return
        showToast({ type: 'error', message: String(err?.message || err) })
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
    try {
      if (active.config?.auth_type === 'oauth') {
        try {
          await extRequest<any>(`/mcp/${active.id}/catalog/refresh?expected_version=${active.version}`, { method: 'POST' })
        } catch (refreshErr: any) {
          const errMsg = String(refreshErr?.message || refreshErr || '')
          const isAuthIssue = /授权|oauth|unauthoriz|401|403/i.test(errMsg)
          if (!isAuthIssue) {
            throw refreshErr
          }
          const authRes = await extRequest<any>(`/mcp/${active.id}/oauth/authorize`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ expected_version: active.version }),
          })
          if (authRes?.authorization_url) {
            setOauthLink(authRes.authorization_url)
            showToast({ type: 'info', message: '请先在授权页面完成 OAuth 授权，再回来点击同步工具目录' })
            return
          }
          throw refreshErr
        }
      } else {
        await extRequest<any>(`/mcp/${active.id}/catalog/refresh?expected_version=${active.version}`, { method: 'POST' })
      }
      const cat = await loadCatalog(active.id)
      showToast({ type: 'success', message: `已同步 ${cat?.catalog?.tools?.length || 0} 个工具` })
      await onChanged(active.id)
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setSyncing(false)
    }
  }, [asset, loadCatalog, onChanged, showToast])

  // Auto-sync tools once when entering Step 2 on an unsynced non-OAuth (or authorized OAuth) asset.
  useEffect(() => {
    if (!open || mode !== 'edit-mcp' || step !== 2 || !asset) return
    if (asset.catalog != null) return
    if (autoSyncedAssetRef.current === asset.id) return
    const isOAuth = asset.config?.auth_type === 'oauth'
    if (isOAuth && !oauthStatus?.authorized) return
    autoSyncedAssetRef.current = asset.id
    void syncTools(asset)
  }, [open, mode, step, asset?.id, asset?.catalog, asset?.config?.auth_type, oauthStatus?.authorized, syncTools])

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
    showToast({ type: 'success', message: '已解析 JSON 并回填到表单，请核对后保存' })
  }

  const persistMcp = async (): Promise<ExtAsset | null> => {
    if (!name.trim()) {
      showToast({ type: 'error', message: '请填写服务名称' })
      return null
    }
    if (!isStdioAsset && !url.trim()) {
      showToast({ type: 'error', message: '请填写服务地址' })
      return null
    }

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

    if (!isStdioAsset) {
      baseConfig.transport = transport
      baseConfig.mode = transport === 'sse' ? 'legacy' : 'auto'
      baseConfig.url = url.trim()
      baseConfig.auth_type = authType
      // Reset stale auth fields from previously selected auth types
      baseConfig.api_key_header = 'X-API-Key'
      baseConfig.secret_header_names = []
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
      if (
        authType === 'oauth' ||
        authType === 'client-credentials' ||
        authType === 'private-key-jwt' ||
        authType === 'enterprise'
      ) {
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
          baseConfig.token_endpoint_auth_method = hasSecret ? 'client_secret_post' : 'none'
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

    const saved = await extRequest<ExtAsset>(asset ? `/mcp/${asset.id}` : '/mcp', {
      method: asset ? 'PUT' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(
        asset
          ? {
              name: name.trim(),
              config: baseConfig,
              enabled: asset.enabled,
              expected_version: asset.version,
            }
          : {
              name: name.trim(),
              config: baseConfig,
              visibility: 'personal',
              enabled: true,
            },
      ),
    })

    const credValues: Record<string, string> = {}
    if (!isStdioAsset) {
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
      finalAsset = await extRequest<ExtAsset>(`/mcp/${saved.id}/credentials`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          values: credValues,
          expected_version: saved.version,
        }),
      })
      setSecretValue('')
      setOauthClientSecret('')
      setPrivateKeyValue('')
      setIdpClientSecret('')
      setIdpSubjectToken('')
    }

    return finalAsset
  }

  const saveMcp = async (goStep2 = false) => {
    setSaving(true)
    try {
      const finalAsset = await persistMcp()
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

  const handleTestConnection = async () => {
    if (testing || saving) return
    setTesting(true)
    setTestResult(null)
    try {
      const saved = await persistMcp()
      if (!saved?.id) return
      await onChanged(saved.id)
      const res = await extRequest<{ connected?: boolean; protocol_version?: string; tool_count?: number }>(
        `/mcp/${saved.id}/test`,
        { method: 'POST' },
      )
      const message = `连接成功（协议 ${res?.protocol_version || 'MCP'}，发现 ${res?.tool_count ?? 0} 个工具）`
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
      const saved = await persistMcp()
      if (!saved?.id) return
      await onChanged(saved.id)
      const authRes = await extRequest<{ authorized?: boolean; authorization_url?: string }>(
        `/mcp/${saved.id}/oauth/authorize`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ expected_version: saved.version }),
        },
      )
      if (authRes?.authorized) {
        setOauthLink('')
        await loadOAuthStatus(saved.id)
        showToast({ type: 'success', message: 'OAuth 已授权，可直接同步工具目录' })
      } else if (authRes?.authorization_url) {
        setOauthLink(authRes.authorization_url)
        window.open(authRes.authorization_url, '_blank', 'noopener,noreferrer')
        showToast({ type: 'info', message: '已打开授权页面，完成授权后返回点击刷新状态' })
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
      try {
        await extRequest(`/mcp/${asset.id}/oauth/revoke`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ expected_version: asset.version }),
        })
      } catch {
        await extRequest(`/mcp/${asset.id}/oauth/token?expected_version=${asset.version}`, {
          method: 'DELETE',
        })
      }
      setOauthLink('')
      await loadOAuthStatus(asset.id)
      showToast({ type: 'success', message: '已撤销 OAuth 授权' })
      await onChanged(asset.id)
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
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
        prev.map((t) => (t.name === toolName ? { ...t, policy: merged } : t)),
      )
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setPolicySaving(false)
    }
  }

  const updateBatchToolPolicies = async (names: string[], patch: ToolPolicy) => {
    if (!asset || policySaving || names.length === 0) return
    setPolicySaving(true)
    try {
      const updates: Record<string, ToolPolicy> = {}
      for (const toolName of names) {
        const target = tools.find((t) => t.name === toolName)
        if (!target?.schema_digest) continue
        const merged: ToolPolicy = {
          enabled: patch.enabled ?? target.policy?.enabled ?? false,
          risk: patch.risk ?? target.policy?.risk ?? 'write',
          require_approval: patch.require_approval ?? target.policy?.require_approval ?? true,
        }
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
        updates[toolName] = merged
      }
      setTools((prev) => prev.map((t) => (updates[t.name] ? { ...t, policy: updates[t.name] } : t)))
      showToast({ type: 'success', message: `已批量更新 ${Object.keys(updates).length} 个工具权限` })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setPolicySaving(false)
    }
  }

  const maybeInstallNewSkill = async (res: any) => {
    const assetId = res?.asset?.id
    const versionId = res?.version?.id
    if (autoInstallSkill && assetId && versionId) {
      await extRequest(`/skill-packages/${assetId}/install`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ version_id: versionId, expected_generation: 0 }),
      })
      return true
    }
    return false
  }

  const uploadSkillZip = async (file: File) => {
    setUploadingSkill(true)
    try {
      const form = new FormData()
      form.append('file', file)
      const res = await extRequest<any>('/skill-packages/import', { method: 'POST', body: form })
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
      const res = await extRequest<any>('/skill-packages', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ markdown: skillMd, visibility: 'personal' }),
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
    if (!asset || uploadingSkill || loadingEditMd) return
    setUploadingSkill(true)
    try {
      const res = await extRequest<any>(`/skill-packages/${asset.id}/markdown`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ markdown: editSkillMd, expected_version: asset.version }),
      })
      let installed = false
      if (autoInstallSkill && res?.version?.id) {
        await extRequest(`/skill-packages/${asset.id}/install`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            version_id: res.version.id,
            expected_generation: asset.install?.generation || 0,
          }),
        })
        installed = true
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
        await extRequest(`/skill-packages/${asset.id}/install`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            version_id: res.version.id,
            expected_generation: asset.install?.generation || 0,
          }),
        })
        installed = true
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
    <div className="fixed inset-0 z-50 flex justify-end bg-slate-900/40 backdrop-blur-[1px]">
      <div className="flex h-full w-full max-w-2xl flex-col border-l border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900">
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
              onClick={onClose}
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
        {mode === 'edit-skill' && canEditSkill && (
          <div className="flex shrink-0 gap-1 border-b border-slate-200 bg-slate-50/70 px-5 py-2 text-xs dark:border-slate-800 dark:bg-slate-950/60">
            {([
              ['overview', '版本与文件'],
              ['edit-md', '编辑 SKILL.md'],
              ['upload-zip', '上传新版本 ZIP'],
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
              {/* Collapsible JSON Quick Parse */}
              {!isStdioAsset && (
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
                <input className={INPUT} placeholder="例如：订单查询 MCP" value={name} onChange={(e) => setName(e.target.value)} />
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
                          onClick={() => setTransport(val)}
                          className={`rounded-md px-3 py-1 text-[11px] font-medium cursor-pointer ${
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
                    <input className={INPUT} placeholder="https://service.example.com/mcp" value={url} onChange={(e) => setUrl(e.target.value)} />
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
                    oauthStatus={oauthStatus}
                    oauthBusy={oauthBusy || saving}
                    oauthLink={oauthLink}
                    onStartOAuth={() => void handleStartOAuth()}
                    onRevokeOAuth={() => void handleRevokeOAuth()}
                    onRefreshOAuthStatus={asset ? () => void loadOAuthStatus(asset.id) : undefined}
                  />
                </>
              )}

              <label className="block space-y-1">
                <span className="font-medium text-slate-700 dark:text-slate-300">用途简介（可选）</span>
                <input className={INPUT} value={description} onChange={(e) => setDescription(e.target.value)} placeholder="简短描述此 MCP 服务的作用" />
              </label>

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
                  className={`rounded-xl border px-3.5 py-2.5 text-xs ${
                    testResult.ok
                      ? 'border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-300'
                      : 'border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300'
                  }`}
                >
                  {testResult.message}
                </div>
              )}
            </div>
          )}

          {mode === 'edit-mcp' && step === 2 && asset && (
            <div className="space-y-4 text-xs">
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-950/60">
                <div>
                  <div className="font-semibold text-slate-800 dark:text-slate-100">
                    已发现 {tools.length} 个工具{catalogStale ? '（目录已过期，请重新同步）' : ''}
                  </div>
                  <div className="text-[11px] text-slate-500">
                    下方可直接勾选启停与设置读写风险级别，变更实时生效。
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
              {oauthLink && (
                <p className="rounded-lg border border-blue-200 bg-blue-50 px-3 py-2 text-blue-700 dark:border-blue-800 dark:bg-blue-950/40 dark:text-blue-300">
                  请先点击{' '}
                  <a href={oauthLink} target="_blank" rel="noopener noreferrer" className="font-semibold underline">
                    完成 OAuth 授权
                  </a>
                  ，再返回点击同步工具目录。
                </p>
              )}
              <div className="space-y-1.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-semibold text-slate-800 dark:text-slate-100">给智能体的使用说明（推荐填写）</span>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={generatingUsage || tools.length === 0}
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
                  className={TEXTAREA}
                  value={usageInstructions}
                  onChange={(e) => setUsageInstructions(e.target.value)}
                  placeholder="例如：查订单前必须先调用 list_tenants；金额字段单位为分，回复前请换算为元。"
                />
              </div>
              {tools.length > 0 && (
                <McpToolList
                  tools={tools}
                  disabled={policySaving}
                  hasOtherCapabilities={false}
                  onPolicyChange={(tName, patch) => void updateSingleToolPolicy(tName, patch)}
                  onBatchPolicyChange={(tNames, patch) => void updateBatchToolPolicies(tNames, patch)}
                />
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

          {mode === 'edit-skill' && asset && (!canEditSkill || editSkillTab === 'overview') && (
            <SkillPackagePanel
              key={`${asset.id}:${asset.version}`}
              assetId={asset.id}
              versions={versions}
              installedVersion={asset.install?.version_id}
              enabled={asset.enabled}
              busy={archiving || uploadingSkill}
              runtimes={runtimes}
              onArchive={canEditSkill ? (versionId) => setArchiveVersionId(versionId) : undefined}
              onInstall={async (versionId) => {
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
                }
              }}
            />
          )}

          {mode === 'edit-skill' && asset && canEditSkill && editSkillTab === 'edit-md' && (
            <div className="space-y-3">
              <p className="text-xs text-slate-500">
                保存后会发布新版本，并自动保留当前版本中的其他文件；frontmatter 中的 name 必须与「{asset.name}」保持一致。
              </p>
              {loadingEditMd ? (
                <div className="flex items-center justify-center gap-2 py-12 text-xs text-slate-500">
                  <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
                  <span>正在加载最新 SKILL.md…</span>
                </div>
              ) : (
                <MarkdownEditor value={editSkillMd} onChange={setEditSkillMd} disabled={uploadingSkill} />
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
          <Button type="button" variant="outline" size="sm" onClick={onClose}>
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
                  <Button
                    type="button"
                    size="sm"
                    disabled={saving || testing}
                    onClick={() => void saveMcp(true)}
                    className="bg-blue-600 text-white hover:bg-blue-500 cursor-pointer"
                  >
                    {saving ? '保存中…' : mode === 'add-mcp' ? '创建并下一步' : '保存并下一步'}
                  </Button>
                </>
              )}
              {mode === 'edit-mcp' && step === 2 && (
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
              disabled={uploadingSkill || loadingEditMd}
              onClick={() => void saveEditedSkillMarkdown()}
              className="bg-blue-600 text-white hover:bg-blue-500 cursor-pointer"
            >
              {uploadingSkill ? '发布中…' : '保存并发布新版本'}
            </Button>
          )}
        </footer>
      </div>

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
    </div>
  )
}
