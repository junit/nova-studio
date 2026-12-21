import React, { useState } from 'react'
import { Activity, Loader2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import type { UnifiedProviderProfile } from '@/stores/apiStore'
import { EndpointLoginFields } from './EndpointLoginFields'
import { buildServiceAuthPayload, type ServiceAuthDraft } from './authDraft'
import {
  OAUTH2_TOKEN_PRESET_OPTIONS,
  PROVIDER_LABELS,
  runAuthTestRequest,
  type AuthTestFeedback,
} from './types'

interface ServiceAuthFieldsProps {
  draft: ServiceAuthDraft
  onChange: (next: ServiceAuthDraft) => void
  profiles: UnifiedProviderProfile[]
  mode: 'doc' | 'custom'
  isEditing?: boolean
  endpoint?: string
  serviceId?: string
  envId?: string
  hasDetectedSecret?: boolean
  allowedSchemes?: string[]
  expectedProvider?: string
  onOpenAccounts?: (profileId?: string) => void
  showToast: (t: { type: 'success' | 'info' | 'warning' | 'error'; message: string }) => void
}

const ALL_SCHEME_OPTIONS: ReadonlyArray<{ value: string; label: string }> = [
  { value: 'none', label: '无需鉴权' },
  { value: 'tc_im_usersig', label: '腾讯云 IM UserSig (SDKAppID + SecretKey)' },
  { value: 'tc3_hmac_sha256', label: '腾讯云 API 3.0 (CAM SecretId / SecretKey)' },
  { value: 'aliyun_acs3', label: '阿里云 AccessKey (AK / SK)' },
  { value: 'endpoint_login', label: '账号密码登录换票 (自定义登录接口)' },
  { value: 'oauth2_client_credentials', label: 'OAuth2 自动换票 (标准/企微/飞书/钉钉/Azure)' },
  { value: 'hmac_template', label: '通用 HMAC 请求签名' },
  { value: 'provider_profile', label: '复用共享凭据 (阿里云/腾讯云/AWS/GCP/Azure)' },
  { value: 'bearer', label: 'Bearer Token' },
  { value: 'api_key', label: 'API Key (Header 或 Query)' },
  { value: 'basic', label: 'Basic 账号密码' },
  { value: 'headers', label: '自定义请求头 (JSON 或 Key: Value)' },
  { value: 'aws_sigv4', label: 'AWS Signature V4' },
  { value: 'gcp_service_account', label: 'GCP Service Account (RS256 JWT)' },
]

export const ServiceAuthFields: React.FC<ServiceAuthFieldsProps> = ({
  draft,
  onChange,
  profiles,
  mode,
  isEditing = false,
  endpoint = '',
  serviceId = '',
  envId = '',
  hasDetectedSecret = false,
  allowedSchemes,
  expectedProvider = '',
  onOpenAccounts,
  showToast,
}) => {
  const [isTestingAuth, setIsTestingAuth] = useState(false)
  const [authTestResult, setAuthTestResult] = useState<AuthTestFeedback | null>(null)
  const schemeOptions = ALL_SCHEME_OPTIONS.filter((opt) => {
    if (allowedSchemes && allowedSchemes.length > 0) {
      return allowedSchemes.includes(opt.value)
    }
    if (opt.value === 'tc_im_usersig' || opt.value === 'tc3_hmac_sha256') return false
    if (mode === 'doc' && (opt.value === 'aws_sigv4' || opt.value === 'gcp_service_account')) return false
    return true
  })

  const patch = (partial: Partial<ServiceAuthDraft>) => {
    onChange({ ...draft, ...partial })
  }

  const handleTestAuth = async () => {
    setIsTestingAuth(true)
    setAuthTestResult(null)
    try {
      const built = buildServiceAuthPayload(draft, profiles)
      const selectedProfile = profiles.find((p) => p.profile_id === built.providerProfileId)
      const res = await runAuthTestRequest({
        auth_scheme:
          draft.authScheme === 'provider_profile'
            ? String(selectedProfile?.auth_scheme || 'none')
            : built.authScheme,
        auth_config: built.authConfig,
        auth_secrets: built.authSecrets,
        endpoint: endpoint.trim(),
        service_id: isEditing ? serviceId : '',
        env_id: isEditing ? envId : '',
        provider_profile_id: built.providerProfileId,
      })
      setAuthTestResult(res)
      showToast({ type: res.ok ? 'success' : 'error', message: res.message })
    } catch (err: any) {
      setAuthTestResult({ ok: false, message: err?.message || '测试鉴权失败' })
    } finally {
      setIsTestingAuth(false)
    }
  }

  const supportsSharedProfile = schemeOptions.some((opt) => opt.value === 'provider_profile')
  const standaloneOptions = schemeOptions.filter((opt) => opt.value !== 'provider_profile')
  const isUsingSharedProfile = draft.authScheme === 'provider_profile'
  const selectedSharedProfile = isUsingSharedProfile
    ? profiles.find((p) => p.profile_id === draft.providerProfileId) || profiles[0] || null
    : null
  const expectedProviderLabel = expectedProvider
    ? PROVIDER_LABELS[expectedProvider] || expectedProvider
    : ''

  return (
    <div className="space-y-2.5">
      {supportsSharedProfile ? (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300">
            凭据来源
          </label>
          <div className="inline-flex rounded-lg bg-slate-100 dark:bg-slate-800/80 p-0.5 text-xs">
            <button
              type="button"
              onClick={() => {
                setAuthTestResult(null)
                patch({
                  authScheme: 'provider_profile',
                  providerProfileId: draft.providerProfileId || profiles[0]?.profile_id || '',
                })
              }}
              className={`rounded-md px-2.5 py-1 text-[11px] font-medium cursor-pointer transition-colors ${
                isUsingSharedProfile
                  ? 'bg-white dark:bg-slate-900 text-slate-900 dark:text-slate-100 shadow-2xs'
                  : 'text-slate-500 hover:text-slate-800 dark:hover:text-slate-200'
              }`}
            >
              复用共享凭据 ({profiles.length})
            </button>
            <button
              type="button"
              onClick={() => {
                setAuthTestResult(null)
                const nextScheme =
                  draft.authScheme !== 'provider_profile'
                    ? draft.authScheme
                    : standaloneOptions[0]?.value || 'none'
                patch({
                  authScheme: nextScheme,
                  providerProfileId: '',
                })
              }}
              className={`rounded-md px-2.5 py-1 text-[11px] font-medium cursor-pointer transition-colors ${
                !isUsingSharedProfile
                  ? 'bg-white dark:bg-slate-900 text-slate-900 dark:text-slate-100 shadow-2xs'
                  : 'text-slate-500 hover:text-slate-800 dark:hover:text-slate-200'
              }`}
            >
              独立鉴权
            </button>
          </div>
        </div>
      ) : null}

      {!isUsingSharedProfile && (
        <div>
          <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">
            鉴权方式
          </label>
          <select
            value={draft.authScheme}
            onChange={(e) => {
              setAuthTestResult(null)
              patch({ authScheme: e.target.value, providerProfileId: '' })
            }}
            className="w-full h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 text-xs"
          >
            {(supportsSharedProfile ? standaloneOptions : schemeOptions).map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </div>
      )}

      {hasDetectedSecret &&
        !draft.secretVal.trim() &&
        (draft.authScheme === 'bearer' || draft.authScheme === 'api_key') && (
          <p className="text-[11px] text-emerald-700 dark:text-emerald-400">
            已从导入内容中检测到密钥，留空即可在导入时自动加密保存，或下方输入新值覆盖。
          </p>
        )}

      {isUsingSharedProfile && (
        <div className="space-y-1.5">
          {profiles.length === 0 ? (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-900/60 px-3 py-2 text-xs text-slate-500">
              <span>暂无{expectedProviderLabel}共享凭据</span>
              {onOpenAccounts && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => onOpenAccounts()}
                  className="h-7 text-[11px] cursor-pointer"
                >
                  去添加 →
                </Button>
              )}
            </div>
          ) : (
            <>
              <div className="flex flex-wrap items-center gap-2">
                <select
                  value={selectedSharedProfile?.profile_id || ''}
                  onChange={(e) => patch({ providerProfileId: e.target.value })}
                  className="flex-1 min-w-[200px] h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 text-xs"
                >
                  {profiles.map((p) => (
                    <option key={p.profile_id} value={p.profile_id}>
                      [{PROVIDER_LABELS[p.provider] || p.provider}] {p.name} ({p.tag})
                    </option>
                  ))}
                </select>
                {onOpenAccounts && (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={() => onOpenAccounts(selectedSharedProfile?.profile_id || undefined)}
                    className="h-8 text-[11px] cursor-pointer"
                  >
                    管理 →
                  </Button>
                )}
              </div>
              {selectedSharedProfile && (
                <p className="text-[11px] font-mono text-slate-500 dark:text-slate-400">
                  {PROVIDER_LABELS[selectedSharedProfile.provider] || selectedSharedProfile.provider}
                  {' · '}
                  {selectedSharedProfile.region || '默认地域'}
                  {' · '}
                  {selectedSharedProfile.has_credentials ? '密钥已加密保存' : '未填密钥'}
                </p>
              )}
            </>
          )}
        </div>
      )}

      {draft.authScheme === 'tc_im_usersig' && (
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-2 rounded-xl bg-slate-50 dark:bg-slate-950/60 p-3 border border-slate-200 dark:border-slate-800">
          <Input type="number" value={draft.tcSdkAppId} onChange={(e) => patch({ tcSdkAppId: e.target.value })} placeholder="SDKAppID (如 1400000000)" className="h-8 text-xs font-mono" />
          <Input value={draft.tcAdminUser} onChange={(e) => patch({ tcAdminUser: e.target.value })} placeholder="管理员 UserID (administrator)" className="h-8 text-xs font-mono" />
          <Input type="password" value={draft.secretVal} onChange={(e) => patch({ secretVal: e.target.value })} placeholder={isEditing ? 'SecretKey（留空保留原密钥）' : '64 位 SecretKey'} className="h-8 text-xs font-mono" />
        </div>
      )}

      {draft.authScheme === 'tc3_hmac_sha256' && (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 rounded-xl bg-slate-50 dark:bg-slate-950/60 p-3 border border-slate-200 dark:border-slate-800">
          <Input value={draft.tcSecretId} onChange={(e) => patch({ tcSecretId: e.target.value })} placeholder={isEditing ? 'CAM SecretId（留空保留）' : 'CAM SecretId (AKID...)'} className="h-8 text-xs font-mono" />
          <Input type="password" value={draft.secretVal} onChange={(e) => patch({ secretVal: e.target.value })} placeholder={isEditing ? 'CAM SecretKey（留空保留）' : 'CAM SecretKey'} className="h-8 text-xs font-mono" />
        </div>
      )}

      {draft.authScheme === 'aliyun_acs3' && (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 rounded-xl bg-slate-50 dark:bg-slate-950/60 p-3 border border-slate-200 dark:border-slate-800">
          <Input value={draft.accessKeyId} onChange={(e) => patch({ accessKeyId: e.target.value })} placeholder={isEditing ? 'AccessKey ID（留空保留）' : 'AccessKey ID (LTAI...)'} className="h-8 text-xs font-mono" />
          <Input type="password" value={draft.secretVal} onChange={(e) => patch({ secretVal: e.target.value })} placeholder={isEditing ? 'AccessKey Secret（留空保留）' : 'AccessKey Secret'} className="h-8 text-xs font-mono" />
        </div>
      )}

      {draft.authScheme === 'headers' && (
        <textarea
          value={draft.headersText}
          onChange={(e) => patch({ headersText: e.target.value })}
          rows={2}
          placeholder={isEditing ? '留空保留原自定义请求头；填 JSON 或每行 Key: Value 覆盖' : 'X-App-Token: secret\nX-Tenant: acme'}
          className="w-full rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-2 text-xs font-mono"
        />
      )}

      {draft.authScheme === 'bearer' && (
        <Input
          type="password"
          value={draft.secretVal}
          onChange={(e) => patch({ secretVal: e.target.value })}
          placeholder={isEditing ? '留空保留原 Bearer Token' : '输入 Bearer Token（加密保存）'}
          className="h-8 text-xs font-mono"
        />
      )}

      {draft.authScheme === 'api_key' && (
        <div className="grid grid-cols-3 gap-2">
          <select
            value={draft.apiKeyIn}
            onChange={(e) => patch({ apiKeyIn: e.target.value as 'header' | 'query' })}
            className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs"
          >
            <option value="header">放 Header 里</option>
            <option value="query">放 URL 参数里</option>
          </select>
          <Input
            value={draft.apiKeyName}
            onChange={(e) => patch({ apiKeyName: e.target.value })}
            placeholder="字段名如 X-API-Key"
            className="h-8 text-xs font-mono"
          />
          <Input
            type="password"
            value={draft.secretVal}
            onChange={(e) => patch({ secretVal: e.target.value })}
            placeholder={isEditing ? '留空保留原密钥' : 'Key 值'}
            className="h-8 text-xs font-mono"
          />
        </div>
      )}

      {draft.authScheme === 'basic' && (
        <div className="grid grid-cols-2 gap-2">
          <Input
            value={draft.username}
            onChange={(e) => patch({ username: e.target.value })}
            placeholder="用户名"
            className="h-8 text-xs"
          />
          <Input
            type="password"
            value={draft.password}
            onChange={(e) => patch({ password: e.target.value })}
            placeholder={isEditing ? '密码（留空保留）' : '密码'}
            className="h-8 text-xs"
          />
        </div>
      )}

      {draft.authScheme === 'aws_sigv4' && (
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 rounded-xl bg-slate-50 dark:bg-slate-950/60 p-3 border border-slate-200 dark:border-slate-800">
          <Input value={draft.accessKeyId} onChange={(e) => patch({ accessKeyId: e.target.value })} placeholder="Access Key ID" className="h-8 text-xs font-mono" />
          <Input type="password" value={draft.secretVal} onChange={(e) => patch({ secretVal: e.target.value })} placeholder={isEditing ? 'Secret Key（留空保留）' : 'Secret Access Key'} className="h-8 text-xs font-mono" />
          <Input value={draft.awsService} onChange={(e) => patch({ awsService: e.target.value })} placeholder="服务 (sts / s3)" className="h-8 text-xs font-mono" />
          <Input value={draft.awsRegion} onChange={(e) => patch({ awsRegion: e.target.value })} placeholder="Region (us-east-1)" className="h-8 text-xs font-mono" />
        </div>
      )}

      {draft.authScheme === 'gcp_service_account' && (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 rounded-xl bg-slate-50 dark:bg-slate-950/60 p-3 border border-slate-200 dark:border-slate-800">
          <Input value={draft.gcpEmail} onChange={(e) => patch({ gcpEmail: e.target.value })} placeholder="Service Account Email" className="h-8 text-xs font-mono" />
          <Input value={draft.oauthScope} onChange={(e) => patch({ oauthScope: e.target.value })} placeholder="OAuth Scope" className="h-8 text-xs font-mono" />
          <textarea
            value={draft.secretVal}
            onChange={(e) => patch({ secretVal: e.target.value })}
            rows={2}
            placeholder={isEditing ? 'PEM Private Key（留空保留）' : '-----BEGIN PRIVATE KEY-----...'}
            className="w-full rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-2 text-xs font-mono sm:col-span-2"
          />
        </div>
      )}

      {draft.authScheme === 'oauth2_client_credentials' && (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 rounded-xl bg-slate-50 dark:bg-slate-950/60 p-3 border border-slate-200 dark:border-slate-800">
          <select
            value={draft.oauthPreset}
            onChange={(e) => {
              const v = e.target.value
              patch({
                oauthPreset: v,
                oauthTokenIn:
                  v === 'wecom' ? 'query' : v === 'feishu' || v === 'dingtalk' ? 'header' : draft.oauthTokenIn,
              })
            }}
            className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs sm:col-span-2"
          >
            {OAUTH2_TOKEN_PRESET_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
          <Input value={draft.oauthUrl} onChange={(e) => patch({ oauthUrl: e.target.value })} placeholder="换票地址 (Token URL，Azure 可留空填 Tenant ID)" className="h-8 text-xs font-mono" />
          <Input value={draft.oauthTenantId} onChange={(e) => patch({ oauthTenantId: e.target.value })} placeholder="Azure Tenant ID (可选)" className="h-8 text-xs font-mono" />
          <Input value={draft.oauthClientId} onChange={(e) => patch({ oauthClientId: e.target.value })} placeholder={isEditing ? 'Client ID（留空保留原配置）' : 'Client ID / CorpID / AppID'} className="h-8 text-xs font-mono" />
          <Input type="password" value={draft.oauthSecret} onChange={(e) => patch({ oauthSecret: e.target.value })} placeholder={isEditing ? 'Client Secret（留空保留）' : 'Client Secret / AppSecret'} className="h-8 text-xs font-mono" />
          <select value={draft.oauthTokenIn} onChange={(e) => patch({ oauthTokenIn: e.target.value as 'header' | 'query' })} className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs">
            <option value="header">Token 放 Authorization Bearer 请求头</option>
            <option value="query">Token 放 URL Query 参数 (如 ?access_token=...)</option>
          </select>
          {draft.oauthTokenIn === 'query' ? (
            <Input value={draft.oauthTokenParam} onChange={(e) => patch({ oauthTokenParam: e.target.value })} placeholder="Query 参数名 (默认 access_token)" className="h-8 text-xs font-mono" />
          ) : (
            <Input value={draft.oauthScope} onChange={(e) => patch({ oauthScope: e.target.value })} placeholder="Scope (可选)" className="h-8 text-xs font-mono" />
          )}
          {draft.oauthPreset === 'custom' && (
            <>
              <select value={draft.oauthMethod} onChange={(e) => patch({ oauthMethod: e.target.value as 'POST' | 'GET' })} className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs">
                <option value="POST">POST 请求换票</option>
                <option value="GET">GET 请求换票</option>
              </select>
              <select value={draft.oauthSendAs} onChange={(e) => patch({ oauthSendAs: e.target.value as 'form' | 'json' | 'query' })} className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs">
                <option value="form">Form 表单提交</option>
                <option value="json">JSON Body 提交</option>
                <option value="query">URL Query 参数提交</option>
              </select>
              <Input value={draft.oauthIdParam} onChange={(e) => patch({ oauthIdParam: e.target.value })} placeholder="ID 参数名" className="h-8 text-xs font-mono" />
              <Input value={draft.oauthSecretParam} onChange={(e) => patch({ oauthSecretParam: e.target.value })} placeholder="Secret 参数名" className="h-8 text-xs font-mono" />
              <Input value={draft.oauthRespPath} onChange={(e) => patch({ oauthRespPath: e.target.value })} placeholder="返回 Token JSON 路径" className="h-8 text-xs font-mono sm:col-span-2" />
            </>
          )}
        </div>
      )}

      {draft.authScheme === 'hmac_template' && (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 rounded-xl bg-slate-50 dark:bg-slate-950/60 p-3 border border-slate-200 dark:border-slate-800">
          <Input value={draft.hmacKeyIdHeader} onChange={(e) => patch({ hmacKeyIdHeader: e.target.value })} placeholder="Key Header 名 (如 X-App-Key)" className="h-8 text-xs font-mono" />
          <Input value={draft.hmacKeyId} onChange={(e) => patch({ hmacKeyId: e.target.value })} placeholder="AppKey / KeyId" className="h-8 text-xs font-mono" />
          <Input type="password" value={draft.secretVal} onChange={(e) => patch({ secretVal: e.target.value })} placeholder={isEditing ? 'Secret Key（留空保留）' : 'HMAC Secret Key'} className="h-8 text-xs font-mono" />
          <Input value={draft.hmacSigHeader} onChange={(e) => patch({ hmacSigHeader: e.target.value })} placeholder="签名 Header" className="h-8 text-xs font-mono" />
          <Input value={draft.hmacTsHeader} onChange={(e) => patch({ hmacTsHeader: e.target.value })} placeholder="时间戳 Header" className="h-8 text-xs font-mono" />
          <Input value={draft.hmacNonceHeader} onChange={(e) => patch({ hmacNonceHeader: e.target.value })} placeholder="随机数 Header" className="h-8 text-xs font-mono" />
          <Input value={draft.hmacTemplate} onChange={(e) => patch({ hmacTemplate: e.target.value })} placeholder="签名原文模板" className="h-8 text-xs font-mono sm:col-span-2" />
        </div>
      )}

      {draft.authScheme === 'endpoint_login' && (
        <EndpointLoginFields
          value={draft.loginDraft}
          onChange={(nextLogin) => patch({ loginDraft: nextLogin })}
          isEditing={isEditing}
        />
      )}

      {draft.authScheme !== 'none' &&
        draft.authScheme !== 'tc_im_usersig' &&
        draft.authScheme !== 'tc3_hmac_sha256' &&
        draft.authScheme !== 'headers' && (
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={isTestingAuth}
            onClick={() => void handleTestAuth()}
            className="h-7 text-[11px] gap-1.5 cursor-pointer"
          >
            {isTestingAuth ? <Loader2 className="h-3 w-3 animate-spin" /> : <Activity className="h-3 w-3" />}
            <span>测试登录 / 换票 / 验签</span>
          </Button>
          {authTestResult && (
            <span
              className={`text-[11px] font-medium ${
                authTestResult.ok ? 'text-emerald-700 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'
              }`}
            >
              {authTestResult.message}
              {authTestResult.cost_ms ? ` (${authTestResult.cost_ms}ms)` : ''}
            </span>
          )}
        </div>
      )}
    </div>
  )
}
