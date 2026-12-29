import React, { useEffect, useState } from 'react'
import { ChevronDown, ChevronRight, ExternalLink, KeyRound, Lock, Plus, RefreshCw, ShieldCheck, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { DYNAMIC_HEADER_VARIABLES } from '@/lib/mcp-endpoints'
import type { ExtAsset } from './types'

export type McpAuthType =
  | 'none'
  | 'api-key'
  | 'bearer'
  | 'headers'
  | 'oauth'
  | 'client-credentials'
  | 'private-key-jwt'
  | 'enterprise'

export interface CustomHeaderRow {
  key: string
  value: string
  configured?: boolean
}

export interface OAuthStatusState {
  asset_version?: number
  authorized: boolean
  expires_at?: number | null
  refresh_available?: boolean
  remote_revocation?: { state: string; retry_available: boolean; retry_after?: number } | null
}

const REVOCATION_LABELS: Record<string, string> = {
  pending: '等待请求远端撤销',
  running: '正在请求服务商撤销',
  succeeded: '服务商已接受撤销请求',
  partial: '部分令牌已撤销，可重试',
  failed: '远端撤销失败，可重试',
  unknown: '远端结果未知，可重试',
  unsupported: '服务商未声明撤销端点',
  unsupported_auth: '撤销端点不支持当前认证方式',
  unsafe_endpoint: '撤销端点未通过来源校验',
  no_tokens: '无可撤销令牌',
  expired: '远端撤销重试已过期',
  credentials_unavailable: '原凭据不可用于远端撤销',
}

const INPUT =
  'h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-xs text-slate-900 focus:border-blue-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'
const TEXTAREA =
  'w-full rounded-lg border border-slate-200 bg-white p-2.5 text-xs font-mono text-slate-900 focus:border-blue-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'

type PrimaryGroup = 'none-or-headers' | 'token' | 'oauth'

const PRIMARY_GROUP_OPTIONS: ReadonlyArray<{ value: PrimaryGroup; label: string }> = [
  { value: 'none-or-headers', label: '无认证 / 自定义头' },
  { value: 'token', label: 'API Key / Token' },
  { value: 'oauth', label: 'OAuth 2.0' },
]

const ENTERPRISE_OAUTH_OPTIONS: ReadonlyArray<{
  value: Exclude<McpAuthType, 'none' | 'api-key' | 'bearer' | 'headers' | 'oauth'>
  label: string
  hint: string
}> = [
  {
    value: 'client-credentials',
    label: '机器凭据（Client Credentials）',
    hint: '使用 Client ID + Secret 直接换取应用级令牌，无需人工登录。',
  },
  {
    value: 'private-key-jwt',
    label: '私钥签名（Private-Key JWT）',
    hint: '使用 PEM 私钥签发 JWT 换取令牌，适用于高安全企业网关。',
  },
  {
    value: 'enterprise',
    label: '企业 SSO 令牌交换（Enterprise ID-JAG）',
    hint: '使用企业 IdP 登录令牌交换目标 MCP 访问令牌，由企业统一管控授权。',
  },
]

function isOAuthAuth(t: McpAuthType): boolean {
  return t === 'oauth' || t === 'client-credentials' || t === 'private-key-jwt' || t === 'enterprise'
}

function isEnterpriseOAuth(t: McpAuthType): boolean {
  return t === 'client-credentials' || t === 'private-key-jwt' || t === 'enterprise'
}

function groupForAuthType(t: McpAuthType): PrimaryGroup {
  if (t === 'none' || t === 'headers') return 'none-or-headers'
  if (t === 'bearer' || t === 'api-key') return 'token'
  return 'oauth'
}

interface Props {
  authType: McpAuthType
  onChangeAuthType: (val: McpAuthType) => void
  apiKeyHeader: string
  onChangeApiKeyHeader: (val: string) => void
  secretValue: string
  onChangeSecretValue: (val: string) => void
  customHeaders: CustomHeaderRow[]
  onChangeCustomHeaders: (rows: CustomHeaderRow[]) => void
  dynamicHeaders?: CustomHeaderRow[]
  onChangeDynamicHeaders?: (rows: CustomHeaderRow[]) => void
  oauthScopes: string
  onChangeOauthScopes: (val: string) => void
  oauthClientId: string
  onChangeOauthClientId: (val: string) => void
  oauthClientSecret: string
  onChangeOauthClientSecret: (val: string) => void
  oauthIssuer: string
  onChangeOauthIssuer: (val: string) => void
  oauthClientMetadataUrl: string
  onChangeOauthClientMetadataUrl: (val: string) => void
  tokenEndpointAuthMethod: 'none' | 'client_secret_post' | 'client_secret_basic'
  onChangeTokenEndpointAuthMethod: (val: 'none' | 'client_secret_post' | 'client_secret_basic') => void
  jwtAlgorithm: 'RS256' | 'ES256'
  onChangeJwtAlgorithm: (val: 'RS256' | 'ES256') => void
  jwtKeyId: string
  onChangeJwtKeyId: (val: string) => void
  privateKeyValue: string
  onChangePrivateKeyValue: (val: string) => void
  idpIssuer: string
  onChangeIdpIssuer: (val: string) => void
  idpClientId: string
  onChangeIdpClientId: (val: string) => void
  idpClientSecret: string
  onChangeIdpClientSecret: (val: string) => void
  idpSubjectToken: string
  onChangeIdpSubjectToken: (val: string) => void
  idpTokenAuthMethod: 'client_secret_basic' | 'client_secret_post'
  onChangeIdpTokenAuthMethod: (val: 'client_secret_basic' | 'client_secret_post') => void
  subjectTokenType:
    | 'urn:ietf:params:oauth:token-type:id_token'
    | 'urn:ietf:params:oauth:token-type:access_token'
  onChangeSubjectTokenType: (
    val:
      | 'urn:ietf:params:oauth:token-type:id_token'
      | 'urn:ietf:params:oauth:token-type:access_token',
  ) => void
  asset?: ExtAsset | null
  disabled?: boolean
  secretAvailable?: boolean
  oauthStatus?: OAuthStatusState | null
  oauthBusy?: boolean
  oauthLink?: string
  savingCredentials?: boolean
  onStartOAuth?: () => void
  onRevokeOAuth?: () => void
  onRefreshOAuthStatus?: () => void
  onClearCredential?: (field: string) => void
  onSaveCredentials?: (values: Record<string, string | null>) => Promise<void> | void
}

function DynamicHeadersSection({
  rows,
  disabled,
  onChange,
}: {
  rows: CustomHeaderRow[]
  disabled?: boolean
  onChange: (next: CustomHeaderRow[]) => void
}) {
  const [expanded, setExpanded] = useState(rows.length > 0)
  return (
    <div className="rounded-lg border border-slate-200 bg-slate-50/50 dark:border-slate-800 dark:bg-slate-900/40">
      <button
        type="button"
        onClick={() => setExpanded((v) => !v)}
        className="flex w-full items-center justify-between gap-2 px-3 py-2 text-left text-xs cursor-pointer"
      >
        <div className="flex items-center gap-1.5">
          {expanded ? <ChevronDown className="h-3.5 w-3.5 text-slate-400" /> : <ChevronRight className="h-3.5 w-3.5 text-slate-400" />}
          <span className="font-medium text-slate-700 dark:text-slate-200">动态上下文请求头（可选）</span>
          {rows.length > 0 && (
            <span className="rounded bg-indigo-100 px-1.5 py-0.2 text-[10px] font-medium text-indigo-700 dark:bg-indigo-950/60 dark:text-indigo-300">
              {rows.length} 项
            </span>
          )}
        </div>
        <span className="text-[10px] text-slate-400">按白名单变量透传调用方身份</span>
      </button>
      {expanded && (
        <div className="space-y-2 border-t border-slate-200/80 p-3 dark:border-slate-800">
          <p className="text-[11px] text-slate-500 dark:text-slate-400">
            每次请求下游 MCP 时实时渲染，仅支持以下白名单变量且不会覆盖静态凭据或 Authorization 头。
          </p>
          <div className="flex flex-wrap gap-1">
            {DYNAMIC_HEADER_VARIABLES.map((v) => (
              <button
                key={v.token}
                type="button"
                disabled={disabled}
                title={v.description}
                onClick={() => {
                  const targetIdx = rows.findIndex((r) => !r.value.trim())
                  if (targetIdx >= 0) {
                    const next = rows.map((r, i) => (i === targetIdx ? { ...r, value: `${r.value}${v.token}` } : r))
                    onChange(next)
                  } else {
                    const defaultKey =
                      v.token.includes('subject') ? 'X-Nova-User'
                      : v.token.includes('tenant') ? 'X-Nova-Tenant'
                      : v.token.includes('issuer') ? 'X-Nova-Issuer'
                      : v.token.includes('bot_id') ? 'X-Nova-Bot'
                      : v.token.includes('delegation') ? 'X-Nova-Delegation'
                      : 'X-Nova-Mode'
                    onChange([...rows, { key: defaultKey, value: v.token }])
                  }
                }}
                className="rounded border border-slate-200 bg-white px-1.5 py-0.5 font-mono text-[10px] text-slate-600 hover:border-indigo-300 hover:text-indigo-700 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300 cursor-pointer"
              >
                {v.token}
              </button>
            ))}
          </div>
          <div className="space-y-1.5">
            {rows.map((row, idx) => (
              <div key={idx} className="flex items-center gap-1.5">
                <input
                  type="text"
                  disabled={disabled}
                  placeholder="X-Nova-User"
                  value={row.key}
                  onChange={(e) => {
                    const next = rows.map((r, i) => (i === idx ? { ...r, key: e.target.value } : r))
                    onChange(next)
                  }}
                  className="h-8 w-36 shrink-0 rounded-lg border border-slate-200 bg-white px-2 font-mono text-xs dark:border-slate-700 dark:bg-slate-950"
                />
                <input
                  type="text"
                  disabled={disabled}
                  placeholder="{{principal.subject}}"
                  value={row.value}
                  onChange={(e) => {
                    const next = rows.map((r, i) => (i === idx ? { ...r, value: e.target.value } : r))
                    onChange(next)
                  }}
                  className="h-8 min-w-0 flex-1 rounded-lg border border-slate-200 bg-white px-2 font-mono text-xs dark:border-slate-700 dark:bg-slate-950"
                />
                <button
                  type="button"
                  disabled={disabled}
                  onClick={() => onChange(rows.filter((_, i) => i !== idx))}
                  className="rounded p-1.5 text-slate-400 hover:bg-rose-50 hover:text-rose-600 disabled:opacity-50 dark:hover:bg-rose-950/40 cursor-pointer"
                  aria-label="删除动态请求头"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            ))}
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={disabled || rows.length >= 16}
            onClick={() => onChange([...rows, { key: '', value: '' }])}
            className="h-7 px-2 text-[11px] gap-1 cursor-pointer"
          >
            <Plus className="h-3 w-3" />
            <span>添加动态请求头</span>
          </Button>
        </div>
      )}
    </div>
  )
}

function ConfiguredBadge({ configured }: { configured?: boolean }) {
  if (!configured) return null
  return (
    <span className="ml-1.5 inline-flex items-center gap-0.5 rounded bg-emerald-50 px-1.5 py-0.2 text-[10px] font-medium text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300">
      <Lock className="h-2.5 w-2.5" />
      已加密保存
    </span>
  )
}

export const McpAuthSection: React.FC<Props> = ({
  authType,
  onChangeAuthType,
  apiKeyHeader,
  onChangeApiKeyHeader,
  secretValue,
  onChangeSecretValue,
  customHeaders,
  onChangeCustomHeaders,
  dynamicHeaders,
  onChangeDynamicHeaders,
  oauthScopes,
  onChangeOauthScopes,
  oauthClientId,
  onChangeOauthClientId,
  oauthClientSecret,
  onChangeOauthClientSecret,
  oauthIssuer,
  onChangeOauthIssuer,
  oauthClientMetadataUrl,
  onChangeOauthClientMetadataUrl,
  tokenEndpointAuthMethod,
  onChangeTokenEndpointAuthMethod,
  jwtAlgorithm,
  onChangeJwtAlgorithm,
  jwtKeyId,
  onChangeJwtKeyId,
  privateKeyValue,
  onChangePrivateKeyValue,
  idpIssuer,
  onChangeIdpIssuer,
  idpClientId,
  onChangeIdpClientId,
  idpClientSecret,
  onChangeIdpClientSecret,
  idpSubjectToken,
  onChangeIdpSubjectToken,
  idpTokenAuthMethod,
  onChangeIdpTokenAuthMethod,
  subjectTokenType,
  onChangeSubjectTokenType,
  asset,
  disabled = false,
  secretAvailable = true,
  oauthStatus,
  oauthBusy = false,
  oauthLink,
  savingCredentials = false,
  onStartOAuth,
  onRevokeOAuth,
  onRefreshOAuthStatus,
  onClearCredential,
  onSaveCredentials,
}) => {
  const [showEnterpriseOAuth, setShowEnterpriseOAuth] = useState<boolean>(() => isEnterpriseOAuth(authType))
  useEffect(() => {
    if (isEnterpriseOAuth(authType)) setShowEnterpriseOAuth(true)
  }, [authType])

  const creds = asset?.credentials || {}
  const activeGroup = groupForAuthType(authType)
  const activeEnterpriseMeta = ENTERPRISE_OAUTH_OPTIONS.find((opt) => opt.value === authType)
  const canInlineSaveCreds = Boolean(asset?.owned && secretAvailable && onSaveCredentials)
  const savedAuthType = String(asset?.config?.auth_type || '')
  const savedHeaderNames = new Set(
    Array.isArray(asset?.config?.secret_header_names) ? asset.config.secret_header_names.map(String) : [],
  )
  const canSaveForCurrentAuth = canInlineSaveCreds && savedAuthType === authType

  const addHeaderRow = () => {
    onChangeCustomHeaders([...customHeaders, { key: '', value: '' }])
  }

  const updateHeaderRow = (idx: number, patch: Partial<CustomHeaderRow>) => {
    onChangeCustomHeaders(customHeaders.map((row, i) => (i === idx ? { ...row, ...patch } : row)))
  }

  const removeHeaderRow = (idx: number) => {
    onChangeCustomHeaders(customHeaders.filter((_, i) => i !== idx))
  }

  const tokenExpired =
    Boolean(oauthStatus?.expires_at) && Number(oauthStatus?.expires_at) * 1000 <= Date.now()
  const statusKind = oauthStatus?.authorized
    ? tokenExpired
      ? oauthStatus?.refresh_available
        ? 'refreshable'
        : 'expired'
      : 'authorized'
    : 'unauthorized'
  const revocationState = oauthStatus?.remote_revocation?.state
  const revocationHint = revocationState ? REVOCATION_LABELS[revocationState] || '请核对远端撤销状态' : ''
  const clearBtn = (field: string) =>
    asset?.owned && creds[field]?.configured && onClearCredential ? (
      <button
        type="button"
        disabled={oauthBusy || savingCredentials}
        onClick={() => onClearCredential(field)}
        className="ml-2 text-[10px] font-normal text-rose-600 hover:underline disabled:opacity-40 dark:text-rose-400 cursor-pointer"
      >
        清除已保存
      </button>
    ) : null

  const inlineSaveBtn = (values: Record<string, string>, label = '仅保存凭据') => {
    if (!canSaveForCurrentAuth || Object.keys(values).length === 0) return null
    return (
      <Button
        type="button"
        size="sm"
        variant="outline"
        disabled={savingCredentials || oauthBusy}
        onClick={() => void onSaveCredentials?.(values)}
        className="h-7 gap-1 px-2 text-[11px] cursor-pointer"
      >
        <KeyRound className="h-3 w-3" />
        <span>{savingCredentials ? '保存中…' : label}</span>
      </Button>
    )
  }

  const pendingHeaderCreds: Record<string, string> = {}
  for (const row of customHeaders) {
    const k = row.key.trim()
    const v = row.value.trim()
    if (k && v && savedHeaderNames.has(k)) {
      pendingHeaderCreds[`header.${k}`] = v
    }
  }

  const pendingEnterpriseCreds: Record<string, string> = {}
  if (authType !== 'private-key-jwt' && oauthClientSecret.trim()) {
    pendingEnterpriseCreds.client_secret = oauthClientSecret.trim()
  }
  if (authType === 'private-key-jwt' && privateKeyValue.trim()) {
    pendingEnterpriseCreds.private_key = privateKeyValue.trim()
  }
  if (authType === 'enterprise') {
    if (idpClientSecret.trim()) pendingEnterpriseCreds['idp.client_secret'] = idpClientSecret.trim()
    if (idpSubjectToken.trim()) pendingEnterpriseCreds['idp.subject_token'] = idpSubjectToken.trim()
  }

  return (
    <div className="space-y-3 rounded-xl border border-slate-200 bg-slate-50/40 p-3.5 dark:border-slate-800 dark:bg-slate-950/30">
      <div className="flex items-center justify-between gap-2">
        <span className="flex items-center gap-1.5 text-xs font-semibold text-slate-800 dark:text-slate-100">
          <ShieldCheck className="h-3.5 w-3.5 text-blue-500" />
          认证方式
        </span>
        {canSaveForCurrentAuth && (
          <span className="inline-flex items-center gap-1 text-[10px] text-slate-400">
            <Lock className="h-2.5 w-2.5" />
            个人凭据支持就地独立保存
          </span>
        )}
      </div>

      {/* Simplified 3-Tier Primary Segmented Selector */}
      <div className="grid grid-cols-3 gap-1 rounded-lg bg-slate-200/60 p-1 dark:bg-slate-800/80" role="radiogroup" aria-label="主要认证类型">
        {PRIMARY_GROUP_OPTIONS.map((opt) => {
          const isSelected = activeGroup === opt.value
          return (
            <button
              key={opt.value}
              type="button"
              role="radio"
              aria-checked={isSelected}
              disabled={disabled}
              onClick={() => {
                if (disabled) return
                if (opt.value === 'none-or-headers') {
                  if (activeGroup !== 'none-or-headers') onChangeAuthType('none')
                } else if (opt.value === 'token') {
                  if (activeGroup !== 'token') onChangeAuthType('bearer')
                } else {
                  if (activeGroup !== 'oauth') onChangeAuthType('oauth')
                }
              }}
              className={`rounded-md px-2.5 py-1.5 text-[11px] font-medium transition-colors disabled:opacity-60 cursor-pointer disabled:cursor-default ${
                isSelected
                  ? 'bg-white text-blue-600 shadow-2xs dark:bg-slate-900 dark:text-blue-400'
                  : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100'
              }`}
            >
              {opt.label}
            </button>
          )
        })}
      </div>

      {/* Group 1: None / Custom Secret Headers */}
      {activeGroup === 'none-or-headers' && (
        <div className="space-y-2.5">
          <div className="flex flex-wrap items-center gap-2 text-[11px]">
            <label className="inline-flex items-center gap-1.5 rounded-md border border-slate-200 bg-white px-2.5 py-1 text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 cursor-pointer">
              <input
                type="checkbox"
                className="accent-blue-600"
                disabled={disabled}
                checked={authType === 'headers'}
                onChange={(e) => onChangeAuthType(e.target.checked ? 'headers' : 'none')}
              />
              <span>附带自定义密钥请求头</span>
            </label>
            {authType === 'none' && (
              <span className="text-slate-500 dark:text-slate-400">
                不附加认证凭据，适用于内网受控或公开只读 MCP 服务。
              </span>
            )}
          </div>

          {authType === 'headers' && (
            <div className="space-y-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-[11px] text-slate-500 dark:text-slate-400">
                  每个请求头的值都会加密保存于宿主保险箱，不以明文返回前端。
                </span>
                <div className="flex items-center gap-2">
                  {inlineSaveBtn(pendingHeaderCreds, '仅保存已有头密钥')}
                  <Button type="button" size="sm" variant="outline" disabled={disabled} onClick={addHeaderRow} className="h-7 px-2 text-[11px] cursor-pointer">
                    <Plus className="mr-1 h-3 w-3" />
                    添加请求头
                  </Button>
                </div>
              </div>
              {customHeaders.length === 0 ? (
                <div className="rounded-lg border border-dashed border-slate-200 py-3 text-center text-[11px] text-slate-400 dark:border-slate-700">
                  点击右上角「添加请求头」录入自定义 Header（如 X-Tenant-Id、X-App-Token）
                </div>
              ) : (
                <div className="space-y-2">
                  {customHeaders.map((row, idx) => (
                    <div key={idx} className="flex items-center gap-2">
                      <input
                        className={INPUT + ' flex-1'}
                        disabled={disabled}
                        value={row.key}
                        onChange={(e) => updateHeaderRow(idx, { key: e.target.value })}
                        placeholder="Header 名称"
                      />
                      <input
                        type="password"
                        className={INPUT + ' flex-1'}
                        disabled={!secretAvailable}
                        value={row.value}
                        onChange={(e) => updateHeaderRow(idx, { value: e.target.value })}
                        placeholder={row.configured ? '已加密保存，留空保留' : 'Header 值'}
                      />
                      {!disabled && (
                        <button
                          type="button"
                          onClick={() => removeHeaderRow(idx)}
                          className="rounded-lg p-1.5 text-slate-400 hover:bg-rose-50 hover:text-rose-600 dark:hover:bg-rose-950/40 cursor-pointer"
                          title="移除此请求头"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* Group 2: Bearer Token / API Key */}
      {activeGroup === 'token' && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center gap-2 text-[11px]">
            <button
              type="button"
              disabled={disabled}
              onClick={() => onChangeAuthType('bearer')}
              className={`rounded-md border px-2.5 py-1 font-medium cursor-pointer ${
                authType === 'bearer'
                  ? 'border-blue-500 bg-blue-50 text-blue-700 dark:border-blue-500 dark:bg-blue-950/40 dark:text-blue-300'
                  : 'border-slate-200 bg-white text-slate-600 hover:border-slate-300 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400'
              }`}
            >
              Bearer Token（Authorization: Bearer）
            </button>
            <button
              type="button"
              disabled={disabled}
              onClick={() => onChangeAuthType('api-key')}
              className={`rounded-md border px-2.5 py-1 font-medium cursor-pointer ${
                authType === 'api-key'
                  ? 'border-blue-500 bg-blue-50 text-blue-700 dark:border-blue-500 dark:bg-blue-950/40 dark:text-blue-300'
                  : 'border-slate-200 bg-white text-slate-600 hover:border-slate-300 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400'
              }`}
            >
              自定义 API Key 请求头
            </button>
          </div>

          {authType === 'api-key' && (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <label className="space-y-1">
                <span className="font-medium text-slate-700 dark:text-slate-300">请求头名称</span>
                <input
                  className={INPUT}
                  disabled={disabled}
                  value={apiKeyHeader}
                  onChange={(e) => onChangeApiKeyHeader(e.target.value)}
                  placeholder="X-API-Key"
                />
                <span className="block text-[10px] text-slate-400">
                  默认 X-API-Key；如需裸 Token 可填 Authorization。
                </span>
              </label>
              <label className="space-y-1">
                <span className="font-medium text-slate-700 dark:text-slate-300">
                  API Key 值
                  <ConfiguredBadge configured={creds.api_key?.configured} />
                  {clearBtn('api_key')}
                </span>
                <div className="flex items-center gap-2">
                  <input
                    type="password"
                    className={INPUT + ' flex-1'}
                    disabled={!secretAvailable}
                    value={secretValue}
                    onChange={(e) => onChangeSecretValue(e.target.value)}
                    placeholder={creds.api_key?.configured ? '留空保留原凭据' : '加密存储于宿主保险箱'}
                  />
                  {secretValue.trim() && inlineSaveBtn({ api_key: secretValue.trim() }, '保存')}
                </div>
              </label>
            </div>
          )}

          {authType === 'bearer' && (
            <label className="block space-y-1">
              <span className="font-medium text-slate-700 dark:text-slate-300">
                Bearer Token
                <ConfiguredBadge configured={creds.token?.configured} />
                {clearBtn('token')}
              </span>
              <div className="flex items-center gap-2">
                <input
                  type="password"
                  className={INPUT + ' flex-1'}
                  disabled={!secretAvailable}
                  value={secretValue}
                  onChange={(e) => onChangeSecretValue(e.target.value)}
                  placeholder={creds.token?.configured ? '留空保留原 Token' : '只需填写 token 本身，自动加 Bearer 前缀'}
                />
                {secretValue.trim() && inlineSaveBtn({ token: secretValue.trim() }, '仅保存 Token')}
              </div>
            </label>
          )}
        </div>
      )}

      {/* Group 3: OAuth 2.0 (Standard primary + collapsible enterprise modes) */}
      {activeGroup === 'oauth' && (
        <div className="space-y-3">
          {/* Standard OAuth 2.0 */}
          {authType === 'oauth' && (
            <div className="space-y-3">
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <label className="space-y-1">
                  <span className="font-medium text-slate-700 dark:text-slate-300">Scopes（可选，空格分隔）</span>
                  <input
                    className={INPUT}
                    disabled={disabled}
                    value={oauthScopes}
                    onChange={(e) => onChangeOauthScopes(e.target.value)}
                    placeholder="例如：read:repos offline_access"
                  />
                </label>
                <label className="space-y-1">
                  <span className="font-medium text-slate-700 dark:text-slate-300">Client ID（可选）</span>
                  <input
                    className={INPUT}
                    disabled={disabled}
                    value={oauthClientId}
                    onChange={(e) => onChangeOauthClientId(e.target.value)}
                    placeholder="留空则自动动态客户端注册"
                  />
                </label>
              </div>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <label className="space-y-1">
                  <span className="font-medium text-slate-700 dark:text-slate-300">
                    Client Secret（可选）
                    <ConfiguredBadge configured={creds.client_secret?.configured} />
                    {clearBtn('client_secret')}
                  </span>
                  <div className="flex items-center gap-2">
                    <input
                      type="password"
                      className={INPUT + ' flex-1'}
                      disabled={!secretAvailable}
                      value={oauthClientSecret}
                      onChange={(e) => onChangeOauthClientSecret(e.target.value)}
                      placeholder={creds.client_secret?.configured ? '留空保留原密钥' : '机密客户端填写'}
                    />
                    {oauthClientSecret.trim() && inlineSaveBtn({ client_secret: oauthClientSecret.trim() }, '保存')}
                  </div>
                </label>
                <label className="space-y-1">
                  <span className="font-medium text-slate-700 dark:text-slate-300">授权服务器 Issuer（可选）</span>
                  <input
                    className={INPUT}
                    disabled={disabled}
                    value={oauthIssuer}
                    onChange={(e) => onChangeOauthIssuer(e.target.value)}
                    placeholder="留空则按 RFC 9728 自动发现"
                  />
                </label>
              </div>
              <label className="block space-y-1">
                <span className="font-medium text-slate-700 dark:text-slate-300">Client Metadata URL（可选，HTTPS）</span>
                <input
                  className={INPUT}
                  disabled={disabled}
                  value={oauthClientMetadataUrl}
                  onChange={(e) => onChangeOauthClientMetadataUrl(e.target.value)}
                  placeholder="https://your-domain/oauth/client-metadata.json"
                />
              </label>

              {/* OAuth Status & Actions */}
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2.5 dark:border-slate-700 dark:bg-slate-900">
                <div className="flex items-center gap-2">
                  <span className="text-[11px] font-medium text-slate-600 dark:text-slate-300">授权状态:</span>
                  {statusKind === 'authorized' && (
                    <span className="rounded-full bg-emerald-50 px-2 py-0.5 text-[10px] font-semibold text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300">
                      已授权
                    </span>
                  )}
                  {statusKind === 'refreshable' && (
                    <span className="rounded-full bg-blue-50 px-2 py-0.5 text-[10px] font-semibold text-blue-700 dark:bg-blue-950/60 dark:text-blue-300">
                      Token 已过期，将自动刷新
                    </span>
                  )}
                  {statusKind === 'expired' && (
                    <span className="rounded-full bg-rose-50 px-2 py-0.5 text-[10px] font-semibold text-rose-700 dark:bg-rose-950/60 dark:text-rose-300">
                      令牌已过期，需重新授权
                    </span>
                  )}
                  {statusKind === 'unauthorized' && (
                    <span className="rounded-full bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-700 dark:bg-amber-950/60 dark:text-amber-300">
                      未授权
                    </span>
                  )}
                  {revocationHint && (
                    <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                      {revocationHint}
                    </span>
                  )}
                  {asset?.owned && onRefreshOAuthStatus && (
                    <button
                      type="button"
                      onClick={onRefreshOAuthStatus}
                      className="rounded p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 cursor-pointer"
                      title="刷新授权状态"
                    >
                      <RefreshCw className="h-3 w-3" />
                    </button>
                  )}
                </div>

                <div className="flex items-center gap-2">
                  {onStartOAuth && (!asset || asset.owned) && (
                    <Button
                      type="button"
                      size="sm"
                      disabled={oauthBusy}
                      onClick={onStartOAuth}
                      className="h-7 bg-blue-600 px-2.5 text-[11px] text-white hover:bg-blue-500 cursor-pointer"
                    >
                      {oauthBusy ? '处理中…' : statusKind === 'unauthorized' ? '保存并弹窗授权' : '重新授权'}
                    </Button>
                  )}
                  {asset?.owned && (statusKind !== 'unauthorized' || oauthStatus?.remote_revocation?.retry_available) && onRevokeOAuth && (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={oauthBusy}
                      onClick={onRevokeOAuth}
                      className="h-7 border-rose-200 px-2.5 text-[11px] text-rose-600 hover:bg-rose-50 dark:border-rose-900 dark:text-rose-400 cursor-pointer"
                    >
                      {oauthStatus?.remote_revocation?.retry_available ? '重试远端撤销' : '撤销授权'}
                    </Button>
                  )}
                </div>
              </div>

              {oauthLink && (
                <p className="flex items-center gap-1.5 rounded-lg border border-blue-200 bg-blue-50 px-3 py-2 text-[11px] text-blue-700 dark:border-blue-800 dark:bg-blue-950/40 dark:text-blue-300">
                  <ExternalLink className="h-3.5 w-3.5 shrink-0" />
                  <span>
                    如浏览器拦截了授权弹窗，请点击{' '}
                    <a href={oauthLink} target="_blank" rel="noopener noreferrer" className="font-semibold underline">
                      手动打开授权页面
                    </a>
                    ，完成后将自动同步状态。
                  </span>
                </p>
              )}
            </div>
          )}

          {/* Collapsible Enterprise OAuth Modes */}
          <div className="rounded-lg border border-slate-200/90 bg-white dark:border-slate-700/90 dark:bg-slate-900/70">
            <button
              type="button"
              onClick={() => setShowEnterpriseOAuth((v) => !v)}
              className="flex w-full items-center justify-between px-3 py-2 text-left text-[11px] font-medium text-slate-600 hover:text-slate-900 dark:text-slate-300 dark:hover:text-slate-100 cursor-pointer"
            >
              <span>
                企业高级授权模式（机器凭据 / 私钥 JWT / 企业 SSO）
                {isEnterpriseOAuth(authType) && activeEnterpriseMeta ? ` · 当前：${activeEnterpriseMeta.label.split('（')[0]}` : ''}
              </span>
              {showEnterpriseOAuth ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            </button>

            {showEnterpriseOAuth && (
              <div className="space-y-3 border-t border-slate-100 p-3 dark:border-slate-800">
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-[120px_1fr] sm:items-center">
                  <label htmlFor="mcp-oauth-grant-type" className="text-[11px] font-medium text-slate-700 dark:text-slate-300">
                    授权模式
                  </label>
                  <select
                    id="mcp-oauth-grant-type"
                    aria-label="OAuth 授权模式"
                    className={INPUT}
                    disabled={disabled}
                    value={authType}
                    onChange={(e) => onChangeAuthType(e.target.value as McpAuthType)}
                  >
                    <option value="oauth">个人授权（Authorization Code · 推荐）</option>
                    {ENTERPRISE_OAUTH_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </div>

                {isOAuthAuth(authType) && authType !== 'oauth' && (
                  <div className="space-y-3">
                    {activeEnterpriseMeta && (
                      <p className="text-[11px] text-slate-500 dark:text-slate-400">{activeEnterpriseMeta.hint}</p>
                    )}
                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                      <label className="space-y-1">
                        <span className="font-medium text-slate-700 dark:text-slate-300">授权服务器 Issuer（必填）</span>
                        <input
                          className={INPUT}
                          disabled={disabled}
                          value={oauthIssuer}
                          onChange={(e) => onChangeOauthIssuer(e.target.value)}
                          placeholder="https://auth.example.com"
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="font-medium text-slate-700 dark:text-slate-300">预注册 Client ID（必填）</span>
                        <input
                          className={INPUT}
                          disabled={disabled}
                          value={oauthClientId}
                          onChange={(e) => onChangeOauthClientId(e.target.value)}
                          placeholder="client-id"
                        />
                      </label>
                    </div>
                    <label className="block space-y-1">
                      <span className="font-medium text-slate-700 dark:text-slate-300">Scopes（可选，空格分隔）</span>
                      <input
                        className={INPUT}
                        disabled={disabled}
                        value={oauthScopes}
                        onChange={(e) => onChangeOauthScopes(e.target.value)}
                        placeholder="mcp:read mcp:write"
                      />
                    </label>

                    {authType !== 'private-key-jwt' && (
                      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                        <label className="space-y-1">
                          <span className="font-medium text-slate-700 dark:text-slate-300">令牌端点认证方式</span>
                          <select
                            className={INPUT}
                            disabled={disabled}
                            value={tokenEndpointAuthMethod === 'none' ? 'client_secret_post' : tokenEndpointAuthMethod}
                            onChange={(e) =>
                              onChangeTokenEndpointAuthMethod(
                                e.target.value as 'client_secret_post' | 'client_secret_basic',
                              )
                            }
                          >
                            <option value="client_secret_post">client_secret_post</option>
                            <option value="client_secret_basic">client_secret_basic</option>
                          </select>
                        </label>
                        <label className="space-y-1">
                          <span className="font-medium text-slate-700 dark:text-slate-300">
                            Client Secret
                            <ConfiguredBadge configured={creds.client_secret?.configured} />
                          </span>
                          <input
                            type="password"
                            className={INPUT}
                            disabled={!secretAvailable}
                            value={oauthClientSecret}
                            onChange={(e) => onChangeOauthClientSecret(e.target.value)}
                            placeholder={creds.client_secret?.configured ? '留空保留原密钥' : '填写客户端密钥'}
                          />
                        </label>
                      </div>
                    )}

                    {authType === 'private-key-jwt' && (
                      <div className="space-y-3">
                        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                          <label className="space-y-1">
                            <span className="font-medium text-slate-700 dark:text-slate-300">JWT 签名算法</span>
                            <select
                              className={INPUT}
                              disabled={disabled}
                              value={jwtAlgorithm}
                              onChange={(e) => onChangeJwtAlgorithm(e.target.value as 'RS256' | 'ES256')}
                            >
                              <option value="RS256">RS256</option>
                              <option value="ES256">ES256</option>
                            </select>
                          </label>
                          <label className="space-y-1">
                            <span className="font-medium text-slate-700 dark:text-slate-300">Key ID (kid，可选)</span>
                            <input
                              className={INPUT}
                              disabled={disabled}
                              value={jwtKeyId}
                              onChange={(e) => onChangeJwtKeyId(e.target.value)}
                              placeholder="key-2026-01"
                            />
                          </label>
                        </div>
                        <label className="block space-y-1">
                          <span className="font-medium text-slate-700 dark:text-slate-300">
                            私钥（PEM）
                            <ConfiguredBadge configured={creds.private_key?.configured} />
                          </span>
                          <textarea
                            rows={4}
                            className={TEXTAREA}
                            disabled={!secretAvailable}
                            value={privateKeyValue}
                            onChange={(e) => onChangePrivateKeyValue(e.target.value)}
                            placeholder={
                              creds.private_key?.configured
                                ? '留空保留已加密私钥'
                                : '-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----'
                            }
                          />
                        </label>
                      </div>
                    )}

                    {authType === 'enterprise' && (
                      <div className="space-y-3 border-t border-slate-200 pt-3 dark:border-slate-700">
                        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                          <label className="space-y-1">
                            <span className="font-medium text-slate-700 dark:text-slate-300">企业 IdP Issuer（必填）</span>
                            <input
                              className={INPUT}
                              disabled={disabled}
                              value={idpIssuer}
                              onChange={(e) => onChangeIdpIssuer(e.target.value)}
                              placeholder="https://idp.corp.example.com"
                            />
                          </label>
                          <label className="space-y-1">
                            <span className="font-medium text-slate-700 dark:text-slate-300">IdP Client ID（必填）</span>
                            <input
                              className={INPUT}
                              disabled={disabled}
                              value={idpClientId}
                              onChange={(e) => onChangeIdpClientId(e.target.value)}
                              placeholder="idp-client-id"
                            />
                          </label>
                        </div>
                        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                          <label className="space-y-1">
                            <span className="font-medium text-slate-700 dark:text-slate-300">IdP 认证方式</span>
                            <select
                              className={INPUT}
                              disabled={disabled}
                              value={idpTokenAuthMethod}
                              onChange={(e) =>
                                onChangeIdpTokenAuthMethod(
                                  e.target.value as 'client_secret_basic' | 'client_secret_post',
                                )
                              }
                            >
                              <option value="client_secret_post">client_secret_post</option>
                              <option value="client_secret_basic">client_secret_basic</option>
                            </select>
                          </label>
                          <label className="space-y-1">
                            <span className="font-medium text-slate-700 dark:text-slate-300">Subject Token 类型</span>
                            <select
                              className={INPUT}
                              disabled={disabled}
                              value={subjectTokenType}
                              onChange={(e) =>
                                onChangeSubjectTokenType(
                                  e.target.value as
                                    | 'urn:ietf:params:oauth:token-type:id_token'
                                    | 'urn:ietf:params:oauth:token-type:access_token',
                                )
                              }
                            >
                              <option value="urn:ietf:params:oauth:token-type:id_token">id_token</option>
                              <option value="urn:ietf:params:oauth:token-type:access_token">access_token</option>
                            </select>
                          </label>
                        </div>
                        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                          <label className="space-y-1">
                            <span className="font-medium text-slate-700 dark:text-slate-300">
                              IdP Client Secret
                              <ConfiguredBadge configured={creds['idp.client_secret']?.configured} />
                            </span>
                            <input
                              type="password"
                              className={INPUT}
                              disabled={!secretAvailable}
                              value={idpClientSecret}
                              onChange={(e) => onChangeIdpClientSecret(e.target.value)}
                              placeholder={creds['idp.client_secret']?.configured ? '留空保留原值' : '可选'}
                            />
                          </label>
                          <label className="space-y-1">
                            <span className="font-medium text-slate-700 dark:text-slate-300">
                              IdP Subject Token
                              <ConfiguredBadge configured={creds['idp.subject_token']?.configured} />
                              {clearBtn('idp.subject_token')}
                            </span>
                            <input
                              type="password"
                              className={INPUT}
                              disabled={!secretAvailable}
                              value={idpSubjectToken}
                              onChange={(e) => onChangeIdpSubjectToken(e.target.value)}
                              placeholder={creds['idp.subject_token']?.configured ? '留空保留原值' : '填写初始身份令牌'}
                            />
                          </label>
                        </div>
                      </div>
                    )}

                    {asset?.owned && (
                      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2.5 dark:border-slate-700 dark:bg-slate-900">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="text-[11px] font-medium text-slate-600 dark:text-slate-300">令牌状态:</span>
                          {statusKind === 'authorized' && (
                            <span className="rounded-full bg-emerald-50 px-2 py-0.5 text-[10px] font-semibold text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300">
                              已获取令牌
                            </span>
                          )}
                          {statusKind === 'refreshable' && (
                            <span className="rounded-full bg-blue-50 px-2 py-0.5 text-[10px] font-semibold text-blue-700 dark:bg-blue-950/60 dark:text-blue-300">
                              Token 已过期，将自动刷新
                            </span>
                          )}
                          {statusKind === 'expired' && (
                            <span className="rounded-full bg-rose-50 px-2 py-0.5 text-[10px] font-semibold text-rose-700 dark:bg-rose-950/60 dark:text-rose-300">
                              令牌已过期，请重试连接
                            </span>
                          )}
                          {statusKind === 'unauthorized' && (
                            <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[10px] font-medium text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                              尚未获取令牌
                            </span>
                          )}
                          {revocationHint && (
                            <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                              {revocationHint}
                            </span>
                          )}
                          {onRefreshOAuthStatus && (
                            <button
                              type="button"
                              onClick={onRefreshOAuthStatus}
                              className="rounded p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 cursor-pointer"
                              title="刷新令牌状态"
                            >
                              <RefreshCw className="h-3 w-3" />
                            </button>
                          )}
                        </div>
                        <div className="flex items-center gap-2">
                          {inlineSaveBtn(pendingEnterpriseCreds, '仅保存企业凭据')}
                          {(statusKind !== 'unauthorized' || oauthStatus?.remote_revocation?.retry_available) && onRevokeOAuth && (
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              disabled={oauthBusy}
                              onClick={onRevokeOAuth}
                              className="h-7 border-rose-200 px-2.5 text-[11px] text-rose-600 hover:bg-rose-50 dark:border-rose-900 dark:text-rose-400 cursor-pointer"
                            >
                              {oauthStatus?.remote_revocation?.retry_available ? '重试远端撤销' : '撤销令牌并断开'}
                            </Button>
                          )}
                        </div>
                      </div>
                    )}
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}
      {onChangeDynamicHeaders && (
        <DynamicHeadersSection
          rows={dynamicHeaders || []}
          disabled={disabled}
          onChange={onChangeDynamicHeaders}
        />
      )}
    </div>
  )
}
