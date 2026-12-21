import type { UnifiedProviderProfile } from '@/stores/apiStore'
import {
  DEFAULT_ENDPOINT_LOGIN,
  buildEndpointLoginPayload,
  hydrateEndpointLoginDraft,
  type CloudProviderChoice,
  type EndpointLoginDraft,
} from './types'

export interface ServiceAuthDraft {
  authScheme: string
  providerProfileId: string
  secretVal: string
  apiKeyName: string
  apiKeyIn: 'header' | 'query'
  username: string
  password: string
  accessKeyId: string
  awsService: string
  awsRegion: string
  gcpEmail: string
  oauthPreset: string
  oauthUrl: string
  oauthTenantId: string
  oauthScope: string
  oauthClientId: string
  oauthSecret: string
  oauthTokenIn: 'header' | 'query'
  oauthTokenParam: string
  oauthIdParam: string
  oauthSecretParam: string
  oauthMethod: 'POST' | 'GET'
  oauthSendAs: 'form' | 'json' | 'query'
  oauthRespPath: string
  headersText: string
  tcSdkAppId: string
  tcAdminUser: string
  tcSecretId: string
  hmacKeyIdHeader: string
  hmacKeyId: string
  hmacSigHeader: string
  hmacTsHeader: string
  hmacNonceHeader: string
  hmacTemplate: string
  loginDraft: EndpointLoginDraft
}

export const DEFAULT_SERVICE_AUTH_DRAFT: ServiceAuthDraft = {
  authScheme: 'none',
  providerProfileId: '',
  secretVal: '',
  apiKeyName: 'X-API-Key',
  apiKeyIn: 'header',
  username: '',
  password: '',
  accessKeyId: '',
  awsService: 'sts',
  awsRegion: 'us-east-1',
  gcpEmail: '',
  oauthPreset: '',
  oauthUrl: '',
  oauthTenantId: '',
  oauthScope: '',
  oauthClientId: '',
  oauthSecret: '',
  oauthTokenIn: 'header',
  oauthTokenParam: 'access_token',
  oauthIdParam: 'client_id',
  oauthSecretParam: 'client_secret',
  oauthMethod: 'POST',
  oauthSendAs: 'form',
  oauthRespPath: 'access_token',
  headersText: '',
  tcSdkAppId: '',
  tcAdminUser: 'administrator',
  tcSecretId: '',
  hmacKeyIdHeader: 'X-App-Key',
  hmacKeyId: '',
  hmacSigHeader: 'X-Signature',
  hmacTsHeader: 'X-Timestamp',
  hmacNonceHeader: 'X-Nonce',
  hmacTemplate: '{method}\\n{path}\\n{timestamp}\\n{nonce}\\n{body_sha256}',
  loginDraft: { ...DEFAULT_ENDPOINT_LOGIN },
}

export function hydrateServiceAuthDraft(
  scheme: string,
  cfg: Record<string, any> = {},
  providerProfileId = ''
): ServiceAuthDraft {
  if (providerProfileId) {
    return {
      ...DEFAULT_SERVICE_AUTH_DRAFT,
      authScheme: 'provider_profile',
      providerProfileId,
      loginDraft: { ...DEFAULT_ENDPOINT_LOGIN },
    }
  }
  const cleanScheme = String(scheme || 'none')
  const base: ServiceAuthDraft = {
    ...DEFAULT_SERVICE_AUTH_DRAFT,
    authScheme: cleanScheme,
    loginDraft: { ...DEFAULT_ENDPOINT_LOGIN },
  }
  if (cleanScheme === 'api_key') {
    base.apiKeyIn = (cfg.in as 'header' | 'query') || 'header'
    base.apiKeyName = String(cfg.name || 'X-API-Key')
  } else if (cleanScheme === 'basic') {
    base.username = String(cfg.username || '')
  } else if (cleanScheme === 'aws_sigv4') {
    base.accessKeyId = String(cfg.access_key_id || '')
    base.awsService = String(cfg.service || 'sts')
    base.awsRegion = String(cfg.region || 'us-east-1')
  } else if (cleanScheme === 'gcp_service_account') {
    base.gcpEmail = String(cfg.client_email || '')
    base.oauthUrl = String(cfg.token_uri || 'https://oauth2.googleapis.com/token')
    base.oauthScope = String(cfg.scope || 'https://www.googleapis.com/auth/cloud-platform')
  } else if (cleanScheme === 'oauth2_client_credentials') {
    base.oauthPreset = String(
      cfg.token_preset || (cfg.token_method || cfg.client_id_param ? 'custom' : '')
    )
    base.oauthUrl = String(cfg.token_url || '')
    base.oauthTenantId = String(cfg.tenant_id || '')
    base.oauthScope = String(cfg.scope || '')
    base.oauthTokenIn = (cfg.token_in as 'header' | 'query') || 'header'
    base.oauthTokenParam = String(cfg.token_param || 'access_token')
    base.oauthIdParam = String(cfg.client_id_param || 'client_id')
    base.oauthSecretParam = String(cfg.client_secret_param || 'client_secret')
    base.oauthMethod = (cfg.token_method as 'POST' | 'GET') || 'POST'
    base.oauthSendAs = (cfg.send_as as 'form' | 'json' | 'query') || 'form'
    base.oauthRespPath = String(cfg.token_response_path || 'access_token')
  } else if (cleanScheme === 'hmac_template') {
    base.hmacKeyIdHeader = String(cfg.key_id_header || 'X-App-Key')
    base.hmacKeyId = String(cfg.key_id || '')
    base.hmacSigHeader = String(cfg.signature_header || 'X-Signature')
    base.hmacTsHeader = String(cfg.timestamp_header || 'X-Timestamp')
    base.hmacNonceHeader = String(cfg.nonce_header || 'X-Nonce')
    base.hmacTemplate = String(cfg.string_to_sign || '').replace(/\n/g, '\\n')
  } else if (cleanScheme === 'endpoint_login') {
    base.loginDraft = hydrateEndpointLoginDraft(cfg)
  } else if (cleanScheme === 'tc_im_usersig') {
    base.tcSdkAppId = cfg.sdkappid ? String(cfg.sdkappid) : ''
    base.tcAdminUser = String(cfg.admin_user || 'administrator')
  } else if (cleanScheme === 'tc3_hmac_sha256') {
    base.tcSecretId = String(cfg.secret_id || '')
  } else if (cleanScheme === 'aliyun_acs3') {
    base.accessKeyId = String(cfg.access_key_id || '')
  }
  return base
}

export function buildServiceAuthPayload(
  draft: ServiceAuthDraft,
  profiles: UnifiedProviderProfile[]
): {
  authScheme: string
  providerProfileId: string
  authConfig: Record<string, any>
  authSecrets: Record<string, any>
} {
  const authConfig: Record<string, any> = {}
  const authSecrets: Record<string, any> = {}
  const scheme = draft.authScheme

  if (scheme === 'provider_profile') {
    return {
      authScheme: 'none',
      providerProfileId: draft.providerProfileId || profiles[0]?.profile_id || '',
      authConfig,
      authSecrets,
    }
  }
  if (scheme === 'bearer') {
    if (draft.secretVal.trim()) authSecrets.token = draft.secretVal.trim()
  } else if (scheme === 'api_key') {
    authConfig.in = draft.apiKeyIn
    authConfig.name = draft.apiKeyName.trim() || 'X-API-Key'
    if (draft.secretVal.trim()) authSecrets.api_key = draft.secretVal.trim()
  } else if (scheme === 'basic') {
    authConfig.username = draft.username.trim()
    if (draft.password) authSecrets.password = draft.password
  } else if (scheme === 'aws_sigv4') {
    if (draft.accessKeyId.trim()) authConfig.access_key_id = draft.accessKeyId.trim()
    authConfig.service = draft.awsService.trim() || 'sts'
    authConfig.region = draft.awsRegion.trim() || 'us-east-1'
    if (draft.secretVal.trim()) authSecrets.secret_access_key = draft.secretVal.trim()
  } else if (scheme === 'gcp_service_account') {
    if (draft.gcpEmail.trim()) authConfig.client_email = draft.gcpEmail.trim()
    if (draft.oauthUrl.trim()) authConfig.token_uri = draft.oauthUrl.trim()
    if (draft.oauthScope.trim()) authConfig.scope = draft.oauthScope.trim()
    if (draft.secretVal.trim()) authSecrets.private_key = draft.secretVal.trim()
  } else if (scheme === 'oauth2_client_credentials') {
    if (draft.oauthPreset && draft.oauthPreset !== 'custom') {
      authConfig.token_preset = draft.oauthPreset
    }
    if (draft.oauthUrl.trim()) authConfig.token_url = draft.oauthUrl.trim()
    if (draft.oauthTenantId.trim()) authConfig.tenant_id = draft.oauthTenantId.trim()
    if (draft.oauthScope.trim()) authConfig.scope = draft.oauthScope.trim()
    authConfig.token_in = draft.oauthTokenIn
    authConfig.token_param = draft.oauthTokenParam.trim() || 'access_token'
    if (draft.oauthPreset === 'custom' || !draft.oauthPreset) {
      authConfig.token_method = draft.oauthMethod
      authConfig.send_as = draft.oauthSendAs
      if (draft.oauthIdParam.trim()) authConfig.client_id_param = draft.oauthIdParam.trim()
      if (draft.oauthSecretParam.trim()) authConfig.client_secret_param = draft.oauthSecretParam.trim()
      if (draft.oauthRespPath.trim()) authConfig.token_response_path = draft.oauthRespPath.trim()
    }
    if (draft.oauthClientId.trim()) authSecrets.client_id = draft.oauthClientId.trim()
    if (draft.oauthSecret) authSecrets.client_secret = draft.oauthSecret
  } else if (scheme === 'hmac_template') {
    if (draft.hmacKeyIdHeader.trim()) authConfig.key_id_header = draft.hmacKeyIdHeader.trim()
    if (draft.hmacKeyId.trim()) authConfig.key_id = draft.hmacKeyId.trim()
    authConfig.signature_header = draft.hmacSigHeader.trim() || 'X-Signature'
    if (draft.hmacTsHeader.trim()) authConfig.timestamp_header = draft.hmacTsHeader.trim()
    if (draft.hmacNonceHeader.trim()) authConfig.nonce_header = draft.hmacNonceHeader.trim()
    authConfig.string_to_sign = draft.hmacTemplate.replace(/\\n/g, '\n')
    if (draft.secretVal.trim()) authSecrets.secret_key = draft.secretVal.trim()
  } else if (scheme === 'endpoint_login') {
    const builtLogin = buildEndpointLoginPayload(draft.loginDraft)
    Object.assign(authConfig, builtLogin.authConfig)
    Object.assign(authSecrets, builtLogin.authSecrets)
  } else if (scheme === 'headers') {
    const raw = draft.headersText.trim()
    if (raw) {
      let hdrs: Record<string, string> = {}
      if (raw.startsWith('{')) {
        const parsed = JSON.parse(raw)
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          for (const [k, v] of Object.entries(parsed)) {
            if (String(k).trim()) hdrs[String(k).trim()] = String(v ?? '')
          }
        }
      } else {
        for (const line of raw.split('\n')) {
          const idx = line.indexOf(':')
          if (idx > 0) {
            const k = line.slice(0, idx).trim()
            const v = line.slice(idx + 1).trim()
            if (k) hdrs[k] = v
          }
        }
      }
      if (Object.keys(hdrs).length > 0) authSecrets.headers = hdrs
    }
  } else if (scheme === 'tc_im_usersig') {
    const parsedId = parseInt(draft.tcSdkAppId, 10)
    authConfig.sdkappid = Number.isFinite(parsedId) && parsedId > 0 ? parsedId : 0
    authConfig.admin_user = draft.tcAdminUser.trim() || 'administrator'
    if (draft.secretVal.trim()) authSecrets.secret_key = draft.secretVal.trim()
  } else if (scheme === 'tc3_hmac_sha256') {
    if (draft.tcSecretId.trim()) authConfig.secret_id = draft.tcSecretId.trim()
    if (draft.secretVal.trim()) authSecrets.secret_key = draft.secretVal.trim()
  } else if (scheme === 'aliyun_acs3') {
    if (draft.accessKeyId.trim()) authConfig.access_key_id = draft.accessKeyId.trim()
    if (draft.secretVal.trim()) authSecrets.access_key_secret = draft.secretVal.trim()
  }

  return { authScheme: scheme, providerProfileId: '', authConfig, authSecrets }
}

export function defaultRegionForProvider(provider: CloudProviderChoice): string {
  if (provider === 'alibaba_cloud') return 'cn-hangzhou'
  if (provider === 'aws') return 'us-east-1'
  if (provider === 'tencent_cloud') return 'ap-guangzhou'
  return 'global'
}

export function buildProviderProfilePayload(input: {
  editingProfileId: string
  provider: CloudProviderChoice
  name: string
  tag: string
  region: string
  endpoint: string
  accessKeyId: string
  accessKeySecret: string
  securityToken: string
  awsServiceName: string
  gcpClientEmail: string
  gcpPrivateKey: string
  gcpScope: string
  gcpProjectId: string
  azureTenantId: string
  azureClientId: string
  azureClientSecret: string
  azureScope: string
  azureSubscriptionId: string
  azureApiVersion: string
}): Record<string, any> {
  let authScheme = 'acs3_hmac_sha256'
  let authConfig: Record<string, any> = {}
  const authSecrets: Record<string, any> = {}
  const extra: Record<string, any> = {}

  if (input.provider === 'tencent_cloud') {
    authScheme = 'tc3_hmac_sha256'
    authConfig = { secret_id: input.accessKeyId.trim() }
    if (input.accessKeySecret.trim()) authSecrets.secret_key = input.accessKeySecret.trim()
    if (input.securityToken.trim()) authSecrets.token = input.securityToken.trim()
  } else if (input.provider === 'aws') {
    authScheme = 'aws_sigv4'
    authConfig = {
      access_key_id: input.accessKeyId.trim(),
      service: input.awsServiceName.trim() || 'sts',
    }
    if (input.accessKeySecret.trim()) authSecrets.secret_access_key = input.accessKeySecret.trim()
    if (input.securityToken.trim()) authSecrets.session_token = input.securityToken.trim()
  } else if (input.provider === 'gcp') {
    authScheme = 'gcp_service_account'
    authConfig = {
      client_email: input.gcpClientEmail.trim(),
      scope: input.gcpScope.trim() || 'https://www.googleapis.com/auth/cloud-platform',
    }
    if (input.gcpPrivateKey.trim()) authSecrets.private_key = input.gcpPrivateKey.trim()
    if (input.gcpProjectId.trim()) extra.default_params = { projectId: input.gcpProjectId.trim() }
  } else if (input.provider === 'azure') {
    authScheme = 'oauth2_client_credentials'
    authConfig = {
      tenant_id: input.azureTenantId.trim(),
      scope: input.azureScope.trim() || 'https://management.azure.com/.default',
    }
    if (input.azureClientId.trim()) authSecrets.client_id = input.azureClientId.trim()
    if (input.azureClientSecret.trim()) authSecrets.client_secret = input.azureClientSecret.trim()
    const azDefaults: Record<string, string> = {}
    if (input.azureSubscriptionId.trim()) azDefaults.subscriptionId = input.azureSubscriptionId.trim()
    if (input.azureApiVersion.trim()) azDefaults['api-version'] = input.azureApiVersion.trim()
    if (Object.keys(azDefaults).length > 0) extra.default_params = azDefaults
  } else {
    authScheme = 'acs3_hmac_sha256'
    authConfig = { access_key_id: input.accessKeyId.trim() }
    if (input.accessKeySecret.trim()) authSecrets.access_key_secret = input.accessKeySecret.trim()
    if (input.securityToken.trim()) authSecrets.security_token = input.securityToken.trim()
  }

  const payload: Record<string, any> = {
    profile_id: input.editingProfileId || `${input.provider}_${Date.now().toString(36)}`,
    provider: input.provider,
    name: input.name.trim(),
    auth_scheme: authScheme,
    tag: input.tag,
    visibility: 'tenant',
    region: input.region.trim(),
    endpoint: input.endpoint.trim(),
    auth_config: authConfig,
    extra,
    activate: !input.editingProfileId,
  }
  if (Object.keys(authSecrets).length > 0) {
    payload.auth_secrets = authSecrets
  }
  return payload
}
