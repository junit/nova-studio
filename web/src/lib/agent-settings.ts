import type { LLMConfigData } from '../components/panels/agent/drawer/types.ts'

export type SettingsPage = 'model' | 'capabilities' | 'web'
export type WebsiteMode = 'disabled' | 'allowlist' | 'all_public'
export type WebsiteRules = { mode: WebsiteMode; allowed_domains: string[]; denied_domains: string[] }
export type DeploymentNetwork = {
  version: number
  values: {
    extension_private_origins: string[]
    extension_trusted_networks?: string[]
    web_private_origins: string[]
    allow_proxy_fake_ip?: boolean
    local_model_allowed_ports?: string
    private_model_hosts?: string[]
  }
  sources: {
    extension_private_origins: 'environment' | 'file' | 'database' | 'default'
    extension_trusted_networks?: 'environment' | 'file' | 'database' | 'default'
    web_private_origins: 'environment' | 'file' | 'database' | 'default'
    allow_proxy_fake_ip?: 'environment' | 'file' | 'database' | 'default'
    local_model_allowed_ports?: 'environment' | 'file' | 'database' | 'default'
    private_model_hosts?: 'environment' | 'file' | 'database' | 'default'
  }
  proxy: string
}
export type Capability = {
  id: string
  title: string
  description: string
  contexts: string[]
  requires: string[]
  enabled: Record<string, boolean>
  default_enabled?: boolean
}
export type WebFetchPolicy = {
  mode?: WebsiteMode
  allow_http?: boolean
  allowed_domains: string[]
  denied_domains?: string[]
  allowed_ports: number[]
  connect_timeout_seconds: number
  total_timeout_seconds: number
  max_response_bytes: number
  max_text_chars: number
  max_concurrent_requests: number
  requests_per_minute: number
  max_redirects?: number
  allow_compression?: boolean
}
export type BrowserPolicy = {
  mode?: WebsiteMode
  allow_http: boolean
  allowed_domains: string[]
  denied_domains?: string[]
  allow_interactions: boolean
  require_approval_for_writes: boolean
  allow_downloads: boolean
  max_session_seconds: number
  max_pages_per_session: number
  max_download_bytes: number
  max_concurrent_connections: number
  per_host_requests_per_minute: number
  max_egress_mb: number
}
export type CapabilityCatalog = {
  version: number
  catalog_version: string
  disabled_ids: string[]
  enabled_ids?: string[]
  web_fetch?: WebFetchPolicy
  extension_network?: WebsiteRules
  browser?: BrowserPolicy
  deployment_network?: DeploymentNetwork | null
  capabilities: Capability[]
}
export type CapabilityDraft = {
  disabledIds: string[]
  enabledIds: string[]
  webPolicy: WebFetchPolicy
  domainText: string
  deniedDomainText: string
  extensionPolicy: WebsiteRules
  extensionAllowedText: string
  extensionDeniedText: string
  browserPolicy: BrowserPolicy
  browserAllowedText: string
  browserDeniedText: string
  deploymentPolicy: DeploymentNetwork | null
  extensionOriginText: string
  extensionTrustedNetworksText: string
  webOriginText: string
  allowProxyFakeIp: boolean
  localModelAllowedPorts: string
  privateModelHostsText: string
}

export const defaultBrowserPolicy: BrowserPolicy = {
  mode: 'disabled',
  allow_http: true,
  allowed_domains: [],
  denied_domains: [],
  allow_interactions: false,
  require_approval_for_writes: true,
  allow_downloads: false,
  max_session_seconds: 120,
  max_pages_per_session: 10,
  max_download_bytes: 10 * 1024 * 1024,
  max_concurrent_connections: 64,
  per_host_requests_per_minute: 180,
  max_egress_mb: 200,
}

export const defaultWebPolicy: WebFetchPolicy = {
  mode: 'allowlist', allow_http: false, denied_domains: [],
  allowed_domains: [], allowed_ports: [443], connect_timeout_seconds: 3, total_timeout_seconds: 10,
  max_response_bytes: 1048576, max_text_chars: 40000, max_concurrent_requests: 2, requests_per_minute: 20,
  max_redirects: 3, allow_compression: true,
}
export const webLimits = [
  ['connect_timeout_seconds', '连接超时（秒）', 1, 10],
  ['total_timeout_seconds', '整体超时（秒）', 2, 30],
  ['max_response_bytes', '响应字节上限', 1024, 2097152],
  ['max_text_chars', '返回文本字符上限', 100, 100000],
  ['max_concurrent_requests', '当前认证范围并发上限', 1, 8],
  ['requests_per_minute', '每分钟请求上限', 1, 120],
] as const

function stripLegacyBrowserFields<T extends Record<string, unknown>>(raw: T | undefined): Partial<BrowserPolicy> {
  if (!raw || typeof raw !== 'object') return {}
  const cleaned = { ...raw }
  delete cleaned.requests_per_minute
  delete cleaned.allowed_resource_domains
  return cleaned as Partial<BrowserPolicy>
}

export function capabilityDraft(catalog: CapabilityCatalog): CapabilityDraft {
  const policy = { ...defaultWebPolicy, ...catalog.web_fetch }
  const extension = catalog.extension_network || { mode: 'all_public' as const, allowed_domains: [], denied_domains: [] }
  const rawBrowser = stripLegacyBrowserFields(catalog.browser as unknown as Record<string, unknown> | undefined)
  const browser: BrowserPolicy = {
    ...defaultBrowserPolicy,
    ...rawBrowser,
    allowed_domains: [...(catalog.browser?.allowed_domains || [])],
    denied_domains: [...(catalog.browser?.denied_domains || [])],
  }
  return {
    disabledIds: [...catalog.disabled_ids], enabledIds: [...(catalog.enabled_ids || [])],
    webPolicy: { ...policy, allowed_domains: [...policy.allowed_domains], allowed_ports: [...policy.allowed_ports] },
    domainText: policy.allowed_domains.join('\n'),
    deniedDomainText: (policy.denied_domains || []).join('\n'),
    extensionPolicy: { ...extension }, extensionAllowedText: extension.allowed_domains.join('\n'),
    extensionDeniedText: extension.denied_domains.join('\n'),
    browserPolicy: browser,
    browserAllowedText: browser.allowed_domains.join('\n'),
    browserDeniedText: (browser.denied_domains || []).join('\n'),
    deploymentPolicy: catalog.deployment_network || null,
    extensionOriginText: catalog.deployment_network?.values.extension_private_origins.join('\n') || '',
    extensionTrustedNetworksText: (catalog.deployment_network?.values.extension_trusted_networks || []).join('\n'),
    webOriginText: catalog.deployment_network?.values.web_private_origins.join('\n') || '',
    allowProxyFakeIp: Boolean(catalog.deployment_network?.values.allow_proxy_fake_ip),
    localModelAllowedPorts: catalog.deployment_network?.values.local_model_allowed_ports || '',
    privateModelHostsText: (catalog.deployment_network?.values.private_model_hosts || []).join('\n'),
  }
}

export function selectedCapability(catalog: CapabilityCatalog, draft: CapabilityDraft, id: string): boolean {
  const item = catalog.capabilities.find((entry) => entry.id === id)
  return !!item && !draft.disabledIds.includes(id) && ((item.default_enabled ?? true) || draft.enabledIds.includes(id))
}

export function effectiveCapability(catalog: CapabilityCatalog, draft: CapabilityDraft, id: string, chain: string[] = []): boolean {
  if (chain.includes(id) || !selectedCapability(catalog, draft, id)) return false
  return catalog.capabilities.find((item) => item.id === id)!.requires.every((dependency) =>
    effectiveCapability(catalog, draft, dependency, [...chain, id]))
}

export function toggleCapability(catalog: CapabilityCatalog, draft: CapabilityDraft, id: string, checked: boolean): CapabilityDraft {
  const item = catalog.capabilities.find((entry) => entry.id === id)
  return {
    ...draft,
    disabledIds: [...draft.disabledIds.filter((value) => value !== id), ...(checked ? [] : [id])],
    enabledIds: [...draft.enabledIds.filter((value) => value !== id), ...(checked && item?.default_enabled === false ? [id] : [])],
  }
}

export function draftWebPolicy(draft: CapabilityDraft): WebFetchPolicy {
  const allowed = lines(draft.domainText)
  return { ...draft.webPolicy, mode: allowed.length === 1 && allowed[0] === '*' ? 'all_public' : draft.webPolicy.mode || 'allowlist',
    allowed_domains: allowed.length === 1 && allowed[0] === '*' ? [] : allowed, denied_domains: lines(draft.deniedDomainText) }
}

export function lines(text: string): string[] { return [...new Set(text.split('\n').map((value) => value.trim()).filter(Boolean))] }
function draftExtensionPolicy(draft: CapabilityDraft): WebsiteRules {
  const allowed = lines(draft.extensionAllowedText)
  return { ...draft.extensionPolicy, mode: draft.extensionPolicy.mode !== 'disabled' && allowed.length === 1 && allowed[0] === '*' ? 'all_public' : draft.extensionPolicy.mode,
    allowed_domains: allowed.length === 1 && allowed[0] === '*' ? [] : allowed, denied_domains: lines(draft.extensionDeniedText) }
}
function draftBrowserPolicy(draft: CapabilityDraft): BrowserPolicy {
  const allowed = lines(draft.browserAllowedText)
  const cleaned = stripLegacyBrowserFields(draft.browserPolicy as unknown as Record<string, unknown>) as BrowserPolicy
  return {
    ...defaultBrowserPolicy,
    ...cleaned,
    mode: allowed.length === 1 && allowed[0] === '*' ? 'all_public' : draft.browserPolicy.mode || 'disabled',
    allowed_domains: allowed.length === 1 && allowed[0] === '*' ? [] : allowed,
    denied_domains: lines(draft.browserDeniedText),
  }
}
function parseLocalModelAllowedPorts(text: string): string {
  const errMsg = '本地模型端口白名单仅支持 1~65535 的逗号分隔端口，或填 * 放行全部非特权端口'
  const raw = text.trim()
  if (!raw) return ''
  const tokens = raw.split(/[\s,]+/).filter(Boolean)
  if (!tokens.length) return ''
  if (tokens.length === 1 && ['*', 'all'].includes(tokens[0].toLowerCase())) return '*'
  const ports = new Set<number>()
  for (const token of tokens) {
    if (['*', 'all'].includes(token.toLowerCase()) || !/^\d+$/.test(token)) {
      throw new SettingsValidationError(errMsg, 'web', 'local-model-ports')
    }
    const port = Number(token)
    if (!Number.isInteger(port) || port < 1 || port > 65535) {
      throw new SettingsValidationError(errMsg, 'web', 'local-model-ports')
    }
    ports.add(port)
    if (ports.size > 64) {
      throw new SettingsValidationError(errMsg, 'web', 'local-model-ports')
    }
  }
  return [...ports].sort((a, b) => a - b).join(',')
}

export function parsePrivateModelHosts(text: string): string[] {
  const errMsg = '内网私有主机请填写准确 IP、CIDR 或域名（不含协议、端口、路径或通配符）'
  const rawItems = text.split(/[\s,]+/).map((value) => value.trim()).filter(Boolean)
  if (rawItems.length > 64) {
    throw new SettingsValidationError('内网私有主机最多配置 64 项', 'web', 'private-model-hosts')
  }
  const seen = new Set<string>()
  const out: string[] = []
  for (const item of rawItems) {
    let host = item.toLowerCase().replace(/\.+$/, '')
    if (
      !host ||
      host.length > 253 ||
      host.includes('//') ||
      /[*%@?#\\\s]/.test(host)
    ) {
      throw new SettingsValidationError(errMsg, 'web', 'private-model-hosts')
    }
    if (host.startsWith('[') && host.endsWith(']')) {
      host = host.slice(1, -1)
    }
    if (host === 'localhost' || host.endsWith('.localhost') || host === '127.0.0.1' || host === '::1') {
      throw new SettingsValidationError('环回地址请使用「本地模型端口白名单」', 'web', 'private-model-hosts')
    }
    if (host.startsWith('169.254.') || host === '100.100.100.200' || host === '168.63.129.16' || host === 'fd00:ec2::254') {
      throw new SettingsValidationError('禁止将云元数据或链路本地地址加入内网私有主机列表', 'web', 'private-model-hosts')
    }
    if (host.includes('/')) {
      if (!/^[0-9a-f.:]+\/\d{1,3}$/i.test(host)) {
        throw new SettingsValidationError(`无效的内网 CIDR 网段：${item}`, 'web', 'private-model-hosts')
      }
      if (host.startsWith('127.') || host.startsWith('169.254.')) {
        throw new SettingsValidationError('禁止将环回或链路本地/云元数据网段加入内网私有主机列表', 'web', 'private-model-hosts')
      }
    } else if (host.includes(':') && !/^[0-9a-f:]+$/i.test(host)) {
      throw new SettingsValidationError('内网私有主机不含端口，请仅填写 IP、CIDR 或域名', 'web', 'private-model-hosts')
    } else if (!host.includes(':')) {
      const labels = host.split('.')
      if (labels.some((label) => !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label))) {
        throw new SettingsValidationError(`无效的内网私有域名或 IP：${item}`, 'web', 'private-model-hosts')
      }
    }
    if (seen.has(host)) {
      throw new SettingsValidationError('内网私有主机不能重复', 'web', 'private-model-hosts')
    }
    seen.add(host)
    out.push(host)
  }
  return out
}

export function parseTrustedNetworks(text: string): string[] {
  const errMsg = '可信内网规则仅支持私网 CIDR/IP、*.域名后缀 或准确内网域名（不含协议、端口或路径）'
  const rawItems = text.split(/[\s,]+/).map((value) => value.trim()).filter(Boolean)
  if (rawItems.length > 64) {
    throw new SettingsValidationError('可信内网网段与域名后缀最多配置 64 项', 'web', 'extension-trusted-networks')
  }
  const seen = new Set<string>()
  const out: string[] = []
  for (const item of rawItems) {
    let entry = item.toLowerCase().replace(/\.+$/, '')
    if (!entry || entry.length > 253 || entry.includes('//') || /[%@?#\\\s]/.test(entry)) {
      throw new SettingsValidationError(errMsg, 'web', 'extension-trusted-networks')
    }
    if (entry.startsWith('[') && entry.endsWith(']')) {
      entry = entry.slice(1, -1)
    }
    if (entry.includes('/')) {
      if (entry.includes('*') || !/^[0-9a-f.:]+\/\d{1,3}$/i.test(entry)) {
        throw new SettingsValidationError(`无效的内网 CIDR 网段：${item}`, 'web', 'extension-trusted-networks')
      }
      const [ipPart, prefixStr] = entry.split('/')
      const prefix = Number(prefixStr)
      const isPrivateV4 =
        /^10\./.test(ipPart) ||
        /^192\.168\./.test(ipPart) ||
        /^172\.(1[6-9]|2\d|3[0-1])\./.test(ipPart) ||
        /^100\.(6[4-9]|[7-9]\d|1[0-1]\d|12[0-7])\./.test(ipPart)
      const isPrivateV6 = /^f[cd][0-9a-f]{0,2}:/i.test(ipPart)
      if ((!isPrivateV4 && !isPrivateV6) || ipPart === '0.0.0.0' || prefix < 8 || ipPart.startsWith('127.') || ipPart.startsWith('169.254.')) {
        throw new SettingsValidationError('可信内网 CIDR 必须是私有网段，禁止公网、0.0.0.0/0、环回或云元数据网段', 'web', 'extension-trusted-networks')
      }
    } else if (entry.startsWith('*.') || entry.startsWith('.')) {
      const suffix = entry.startsWith('*.') ? entry.slice(2) : entry.slice(1)
      const labels = suffix.split('.')
      if (!suffix || suffix.includes('*') || suffix.includes(':') || suffix === 'localhost' || suffix.endsWith('.localhost') || labels.length < 2 || labels.some((l) => !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(l))) {
        throw new SettingsValidationError('内网域名后缀至少包含两段有效域名，如 *.corp.internal 或 *.svc.cluster.local', 'web', 'extension-trusted-networks')
      }
      entry = `*.${suffix}`
    } else if (entry.includes('*')) {
      throw new SettingsValidationError('通配符仅支持域名前缀 *.example.internal', 'web', 'extension-trusted-networks')
    } else if (entry.includes(':') && !/^[0-9a-f:]+$/i.test(entry)) {
      throw new SettingsValidationError(errMsg, 'web', 'extension-trusted-networks')
    } else if (/^\d+\.\d+\.\d+\.\d+$/.test(entry)) {
      const isPrivateV4 =
        /^10\./.test(entry) ||
        /^192\.168\./.test(entry) ||
        /^172\.(1[6-9]|2\d|3[0-1])\./.test(entry) ||
        /^100\.(6[4-9]|[7-9]\d|1[0-1]\d|12[0-7])\./.test(entry)
      if (!isPrivateV4 || entry.startsWith('127.') || entry.startsWith('169.254.') || entry === '100.100.100.200') {
        throw new SettingsValidationError('可信内网 IP 必须是私有地址，禁止公网、环回或云元数据地址', 'web', 'extension-trusted-networks')
      }
    } else if (!entry.includes(':')) {
      const labels = entry.split('.')
      if (entry === 'localhost' || entry.endsWith('.localhost') || labels.length < 2 || labels.some((l) => !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(l))) {
        throw new SettingsValidationError(`无效的内网域名：${item}`, 'web', 'extension-trusted-networks')
      }
    }
    if (seen.has(entry)) {
      throw new SettingsValidationError('可信内网网段与域名后缀不能重复', 'web', 'extension-trusted-networks')
    }
    seen.add(entry)
    out.push(entry)
  }
  return out
}

export function deploymentChanged(catalog: CapabilityCatalog, draft: CapabilityDraft): boolean {
  const saved = catalog.deployment_network
  if (!saved) return false
  const savedPorts = (saved.values.local_model_allowed_ports || '').trim()
  let portsChanged = false
  try {
    portsChanged = parseLocalModelAllowedPorts(draft.localModelAllowedPorts) !== savedPorts
  } catch {
    portsChanged = draft.localModelAllowedPorts.trim() !== savedPorts
  }
  const savedHosts = saved.values.private_model_hosts || []
  let hostsChanged = false
  try {
    hostsChanged = JSON.stringify(parsePrivateModelHosts(draft.privateModelHostsText)) !== JSON.stringify(savedHosts)
  } catch {
    hostsChanged = draft.privateModelHostsText.trim() !== savedHosts.join('\n')
  }
  const savedTrusted = saved.values.extension_trusted_networks || []
  let trustedChanged = false
  try {
    trustedChanged = JSON.stringify(parseTrustedNetworks(draft.extensionTrustedNetworksText)) !== JSON.stringify(savedTrusted)
  } catch {
    trustedChanged = draft.extensionTrustedNetworksText.trim() !== savedTrusted.join('\n')
  }
  return (
    JSON.stringify(lines(draft.extensionOriginText)) !== JSON.stringify(saved.values.extension_private_origins) ||
    JSON.stringify(lines(draft.webOriginText)) !== JSON.stringify(saved.values.web_private_origins) ||
    draft.allowProxyFakeIp !== Boolean(saved.values.allow_proxy_fake_ip) ||
    portsChanged ||
    hostsChanged ||
    trustedChanged
  )
}

function normalizeFallbackModels(values?: string[]): string[] {
  if (!Array.isArray(values)) return []
  const seen = new Set<string>()
  const out: string[] = []
  for (const item of values) {
    const trimmed = String(item || '').trim()
    if (!trimmed) continue
    const key = trimmed.toLowerCase()
    if (seen.has(key)) continue
    seen.add(key)
    out.push(trimmed)
  }
  return out
}

function normalizeEmbeddingConfig(cfg?: LLMConfigData['embedding']) {
  return {
    enabled: Boolean(cfg?.enabled),
    provider: (cfg?.provider ?? '').trim(),
    model_name: (cfg?.model_name ?? '').trim(),
    base_url: (cfg?.base_url ?? '').trim(),
  }
}

function normalizeRerankConfig(cfg?: LLMConfigData['rerank']) {
  return {
    enabled: Boolean(cfg?.enabled),
    provider: (cfg?.provider ?? '').trim(),
    model_name: (cfg?.model_name ?? '').trim(),
    base_url: (cfg?.base_url ?? '').trim(),
    top_n: cfg?.top_n ?? 4,
  }
}

function normalizeVisionConfig(cfg?: LLMConfigData['vision']) {
  return {
    enabled: Boolean(cfg?.enabled),
    provider: (cfg?.provider ?? '').trim(),
    model_name: (cfg?.model_name ?? '').trim(),
    base_url: (cfg?.base_url ?? '').trim(),
    api_protocol: cfg?.api_protocol ?? 'auto',
  }
}

// Compare editable fields only: masked credentials and API response metadata are not drafts.
function modelValues(config: LLMConfigData) {
  return {
    provider: config.provider, model_name: config.model_name.trim(), base_url: config.base_url.trim(),
    temperature: config.temperature, max_steps: config.max_steps ?? 30,
    reasoning_effort: config.reasoning_effort ?? 'default',
    api_protocol: config.api_protocol ?? 'auto',
    context_budget: config.context_budget ?? 32000, max_context_turns: config.max_context_turns ?? 25,
    summary_model_name: (config.summary_model_name ?? '').trim(),
    fallback_models: normalizeFallbackModels(config.fallback_models),
    topic_idle_timeout_minutes: config.topic_idle_timeout_minutes ?? 240,
    embedding: normalizeEmbeddingConfig(config.embedding),
    rerank: normalizeRerankConfig(config.rerank),
    vision: normalizeVisionConfig(config.vision),
  }
}

export function modelChanged(
  config: LLMConfigData,
  saved: LLMConfigData,
  key: string,
  extraKeys?: { embeddingApiKey?: string; rerankApiKey?: string; visionApiKey?: string },
): boolean {
  return (
    !!key.trim() ||
    !!extraKeys?.embeddingApiKey?.trim() ||
    !!extraKeys?.rerankApiKey?.trim() ||
    !!extraKeys?.visionApiKey?.trim() ||
    JSON.stringify(modelValues(config)) !== JSON.stringify(modelValues(saved))
  )
}

export function providerProfileChanged(
  config: LLMConfigData,
  saved: LLMConfigData,
  key: string,
  fallbackDefaults?: { model_name: string; base_url: string },
  extraKeys?: { embeddingApiKey?: string; rerankApiKey?: string; visionApiKey?: string },
): boolean {
  if (key.trim() || extraKeys?.embeddingApiKey?.trim() || extraKeys?.rerankApiKey?.trim() || extraKeys?.visionApiKey?.trim()) return true
  const runtimeChanged =
    config.temperature !== saved.temperature ||
    (config.max_steps ?? 30) !== (saved.max_steps ?? 30) ||
    (config.context_budget ?? 32000) !== (saved.context_budget ?? 32000) ||
    (config.max_context_turns ?? 25) !== (saved.max_context_turns ?? 25) ||
    (config.topic_idle_timeout_minutes ?? 240) !== (saved.topic_idle_timeout_minutes ?? 240) ||
    JSON.stringify(normalizeEmbeddingConfig(config.embedding)) !== JSON.stringify(normalizeEmbeddingConfig(saved.embedding)) ||
    JSON.stringify(normalizeRerankConfig(config.rerank)) !== JSON.stringify(normalizeRerankConfig(saved.rerank)) ||
    JSON.stringify(normalizeVisionConfig(config.vision)) !== JSON.stringify(normalizeVisionConfig(saved.vision))
  if (runtimeChanged) return true

  const savedProfile =
    saved.provider_profiles?.[config.provider] ||
    (config.provider === saved.provider
      ? {
          model_name: saved.model_name,
          base_url: saved.base_url,
          summary_model_name: saved.summary_model_name ?? '',
          fallback_models: saved.fallback_models ?? [],
          reasoning_effort: saved.reasoning_effort ?? 'default',
          api_protocol: saved.api_protocol ?? 'auto',
        }
      : {
          model_name: fallbackDefaults?.model_name ?? '',
          base_url: fallbackDefaults?.base_url ?? '',
          summary_model_name: '',
          fallback_models: [],
          reasoning_effort: 'default' as const,
          api_protocol: 'auto' as const,
        })

  const currentFields = {
    model_name: config.model_name.trim(),
    base_url: config.base_url.trim(),
    summary_model_name: (config.summary_model_name ?? '').trim(),
    fallback_models: normalizeFallbackModels(config.fallback_models),
    reasoning_effort: config.reasoning_effort ?? 'default',
    api_protocol: config.api_protocol ?? 'auto',
  }
  const savedFields = {
    model_name: (savedProfile.model_name ?? '').trim(),
    base_url: (savedProfile.base_url ?? '').trim(),
    summary_model_name: (savedProfile.summary_model_name ?? '').trim(),
    fallback_models: normalizeFallbackModels(savedProfile.fallback_models),
    reasoning_effort: savedProfile.reasoning_effort ?? 'default',
    api_protocol: savedProfile.api_protocol ?? 'auto',
  }
  return JSON.stringify(currentFields) !== JSON.stringify(savedFields)
}

export function policyChanged(catalog: CapabilityCatalog, draft: CapabilityDraft): boolean {
  const ids = (values: string[]) => JSON.stringify([...values].sort())
  const baselineBrowser: BrowserPolicy = {
    ...defaultBrowserPolicy,
    ...stripLegacyBrowserFields(catalog.browser as unknown as Record<string, unknown> | undefined),
  }
  return ids(draft.disabledIds) !== ids(catalog.disabled_ids) ||
    ids(draft.enabledIds) !== ids(catalog.enabled_ids || []) ||
    JSON.stringify(draftWebPolicy(draft)) !== JSON.stringify({ ...defaultWebPolicy, ...catalog.web_fetch }) ||
    JSON.stringify(draftExtensionPolicy(draft)) !== JSON.stringify(catalog.extension_network || { mode: 'all_public', allowed_domains: [], denied_domains: [] }) ||
    JSON.stringify(draftBrowserPolicy(draft)) !== JSON.stringify(baselineBrowser)
}

export class SettingsValidationError extends Error {
  page: SettingsPage
  field: string
  constructor(message: string, page: SettingsPage, field: string) {
    super(message)
    this.page = page
    this.field = field
  }
}

// Match WebsiteRules and the stricter web canonical_domain without resolving DNS.
function settingsDomain(value: string, web: boolean): string | null {
  const wildcard = value.startsWith('*.')
  const raw = wildcard ? value.slice(2) : value
  if (!raw || value.length > 255 || web && raw.length > 253 || /[\s/:?#@%*\[\]\\]/.test(raw)) return null
  try {
    const host = new URL('https://' + raw).hostname.toLowerCase().replace(/\.+$/, '')
    if (!host || host.length > 253 || host.split('.').some(label => !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label))
      || /^\d+\.\d+\.\d+\.\d+$/.test(host)
      || web && (!host.includes('.') || /\.(?:localhost|local|internal)$/.test(host))) return null
    return (wildcard ? '*.' : '') + host
  } catch { return null }
}

export const modelLimits = [
  ['max_steps', '执行轮数上限', 1, 200, 1], ['temperature', '模型温度', 0, 2, 0.1],
  ['context_budget', '上下文字符预算', 1024, 2000000, 1], ['max_context_turns', '保留对话轮数', 1, 200, 1],
] as const

function validateSettings(
  model: LLMConfigData,
  catalog: CapabilityCatalog,
  draft: CapabilityDraft,
  apiKey = '',
  extraKeys?: { embeddingApiKey?: string; rerankApiKey?: string; visionApiKey?: string },
) {
  if (!model.model_name.trim()) throw new SettingsValidationError('请输入模型标识', 'model', 'model-name')
  for (const [value, limit, field, label] of [
    [model.provider, 64, 'model-provider', '模型提供商'], [model.model_name, 256, 'model-name', '模型标识'],
    [model.summary_model_name ?? '', 256, 'model-summary-name', '压缩模型标识'],
    [model.base_url, 2048, 'model-url', 'Base URL'], [apiKey, 4096, 'model-key', 'API Key'],
    [model.embedding?.model_name ?? '', 256, 'embedding-model-name', 'Embedding 模型标识'],
    [model.embedding?.base_url ?? '', 2048, 'embedding-base-url', 'Embedding Base URL'],
    [extraKeys?.embeddingApiKey ?? '', 4096, 'embedding-api-key', 'Embedding API Key'],
    [model.rerank?.model_name ?? '', 256, 'rerank-model-name', 'Rerank 模型标识'],
    [model.rerank?.base_url ?? '', 2048, 'rerank-base-url', 'Rerank Base URL'],
    [extraKeys?.rerankApiKey ?? '', 4096, 'rerank-api-key', 'Rerank API Key'],
    [model.vision?.model_name ?? '', 256, 'vision-model-name', 'VLM 视觉模型标识'],
    [model.vision?.base_url ?? '', 2048, 'vision-base-url', 'VLM Base URL'],
    [extraKeys?.visionApiKey ?? '', 4096, 'vision-api-key', 'VLM API Key'],
  ] as const) {
    if (value.length > limit) throw new SettingsValidationError(`${label}不能超过 ${limit} 个字符`, 'model', field)
  }
  const values = modelValues(model)
  if (values.embedding.enabled && !values.embedding.model_name) {
    throw new SettingsValidationError('启用向量模型时请填写 Embedding 模型标识', 'model', 'embedding-model-name')
  }
  if (values.embedding.enabled && values.embedding.provider === 'custom' && !values.embedding.base_url) {
    throw new SettingsValidationError('使用自定义向量服务时请填写 Base URL', 'model', 'embedding-base-url')
  }
  if (values.rerank.enabled && !values.rerank.model_name) {
    throw new SettingsValidationError('启用重排模型时请填写 Rerank 模型标识', 'model', 'rerank-model-name')
  }
  if (values.rerank.enabled && values.rerank.provider === 'custom' && !values.rerank.base_url) {
    throw new SettingsValidationError('使用自定义重排服务时请填写 Base URL', 'model', 'rerank-base-url')
  }
  if (!Number.isInteger(values.rerank.top_n) || values.rerank.top_n < 1 || values.rerank.top_n > 20) {
    throw new SettingsValidationError('Rerank 精排返回数必须为 1 至 20 的整数', 'model', 'rerank-top-n')
  }
  if (values.vision.enabled && !values.vision.model_name) {
    throw new SettingsValidationError('启用视觉旁路模型时请填写 VLM 模型标识', 'model', 'vision-model-name')
  }
  if (values.vision.enabled && values.vision.provider === 'custom' && !values.vision.base_url) {
    throw new SettingsValidationError('使用自定义视觉服务时请填写 Base URL', 'model', 'vision-base-url')
  }
  if (values.fallback_models.length > 5) {
    throw new SettingsValidationError('备选降级模型最多配置 5 个', 'model', 'model-fallback-models')
  }
  for (const fb of values.fallback_models) {
    if (fb.length > 256) {
      throw new SettingsValidationError('备选降级模型名称不能超过 256 个字符', 'model', 'model-fallback-models')
    }
  }
  for (const [key, label, min, max] of modelLimits) {
    const integer = key !== 'temperature'
    const value = values[key]
    if (!Number.isFinite(value) || (integer && !Number.isInteger(value)) || value < min || value > max) {
      throw new SettingsValidationError(`${label}必须为 ${min} 至 ${max} 的${integer ? '整数' : '数值'}`, 'model', `model-${key}`)
    }
  }
  if (!Number.isInteger(values.topic_idle_timeout_minutes) || values.topic_idle_timeout_minutes < 0 || values.topic_idle_timeout_minutes > 10080) {
    throw new SettingsValidationError('话题超时自动切段必须为 0 至 10080 的整数', 'model', 'model-topic_idle_timeout_minutes')
  }
  const policy = draftWebPolicy(draft)
  const extension = draftExtensionPolicy(draft)
  for (const [mode, field] of [[policy.mode, 'web-mode'], [extension.mode, 'extension-mode']] as const) {
    if (!['disabled', 'allowlist', 'all_public'].includes(mode || '')) throw new SettingsValidationError('请选择有效的网站访问方式', 'web', field)
  }
  for (const [values, field] of [[policy.allowed_domains, 'web-domains'], [policy.denied_domains || [], 'web-denied'],
    [extension.allowed_domains, 'extension-domains'], [extension.denied_domains, 'extension-denied']] as const) {
    if (values.length > 64) throw new SettingsValidationError('每份网站列表最多 64 项', 'web', field)
    const seen = new Set<string>()
    for (const value of values) {
      const host = settingsDomain(value, field.startsWith('web-'))
      if (!host) {
        throw new SettingsValidationError(field.startsWith('web-') ? '请输入完整域名或 *.example.com，不支持 IP、单标签主机及 .local/.internal/.localhost 域名' : '请输入有效域名或 *.example.com，不填写协议、路径、IP 或其它通配符', 'web', field)
      }
      if (seen.has(host)) throw new SettingsValidationError('域名不能重复（大小写、尾点和国际化域名按同一主机计算）', 'web', field)
      seen.add(host)
    }
  }
  if (policy.allowed_ports.length !== 1 || policy.allowed_ports[0] !== 443) throw new SettingsValidationError('网页读取仅支持 HTTPS 443 端口', 'web', 'web-domains')
  for (const [key, label, min, max] of webLimits) {
    if (!Number.isInteger(policy[key]) || policy[key] < min || policy[key] > max) {
      throw new SettingsValidationError(`${label}必须为 ${min} 至 ${max} 的整数`, 'web', `web-${key}`)
    }
  }
  if (policy.connect_timeout_seconds > policy.total_timeout_seconds) {
    throw new SettingsValidationError('连接超时不能大于整体超时', 'web', 'web-connect_timeout_seconds')
  }
  const maxRedirects = policy.max_redirects ?? 0
  if (!Number.isInteger(maxRedirects) || maxRedirects < 0 || maxRedirects > 3) {
    throw new SettingsValidationError('最大重定向跳数必须为 0 至 3 的整数', 'web', 'web-max_redirects')
  }
  if (selectedCapability(catalog, draft, 'web_fetch') && policy.mode === 'allowlist' && !policy.allowed_domains.length) {
    throw new SettingsValidationError('启用网页读取前必须批准至少一个完整域名', 'web', 'web-domains')
  }
  const browser = draftBrowserPolicy(draft)
  if (!['disabled', 'allowlist', 'all_public'].includes(browser.mode || '')) {
    throw new SettingsValidationError('请选择有效的浏览器沙箱访问范围', 'web', 'browser-mode')
  }
  for (const [bValues, bField] of [
    [browser.allowed_domains, 'browser-domains'],
    [browser.denied_domains || [], 'browser-denied'],
  ] as const) {
    if (bValues.length > 64) throw new SettingsValidationError('每份浏览器域名列表最多 64 项', 'web', bField)
    for (const value of bValues) {
      if (!settingsDomain(value, true)) {
        throw new SettingsValidationError('请输入完整域名或 *.example.com，不支持 IP、单标签主机及 .local/.internal/.localhost 域名', 'web', bField)
      }
    }
  }
  if (selectedCapability(catalog, draft, 'browser')) {
    if (browser.mode === 'disabled') {
      throw new SettingsValidationError('启用隔离浏览器沙箱前请选择访问范围', 'web', 'browser-mode')
    }
    if (browser.mode === 'allowlist' && !browser.allowed_domains.length) {
      throw new SettingsValidationError('启用隔离浏览器沙箱前请至少填写一个允许域名', 'web', 'browser-domains')
    }
  }
  for (const [bVal, bLabel, bMin, bMax, bField] of [
    [browser.max_session_seconds, '浏览器单会话超时', 30, 600, 'browser-max-sec'],
    [browser.max_pages_per_session, '浏览器单会话最大页面数', 1, 50, 'browser-max-pages'],
    [browser.max_concurrent_connections, '浏览器最大并发连接数', 8, 256, 'browser-max-conns'],
    [browser.per_host_requests_per_minute, '浏览器单域名防洪上限', 0, 2000, 'browser-per-host-rpm'],
    [browser.max_egress_mb, '浏览器单会话流量上限', 0, 2048, 'browser-max-egress-mb'],
  ] as const) {
    if (!Number.isInteger(bVal) || bVal < bMin || bVal > bMax) {
      throw new SettingsValidationError(`${bLabel}必须为 ${bMin} 至 ${bMax} 的整数`, 'web', bField)
    }
  }
  if (draft.deploymentPolicy) {
    if (
      ['environment', 'file'].includes(draft.deploymentPolicy.sources.allow_proxy_fake_ip || '') &&
      draft.allowProxyFakeIp !== Boolean(draft.deploymentPolicy.values.allow_proxy_fake_ip)
    ) {
      throw new SettingsValidationError('此字段由部署配置锁定，请修改对应环境变量或配置文件', 'web', 'deployment-fake-ip')
    }
    const savedPorts = (draft.deploymentPolicy.values.local_model_allowed_ports || '').trim()
    if (['environment', 'file'].includes(draft.deploymentPolicy.sources.local_model_allowed_ports || '')) {
      let matches = false
      try {
        matches = parseLocalModelAllowedPorts(draft.localModelAllowedPorts) === savedPorts
      } catch {
        matches = draft.localModelAllowedPorts.trim() === savedPorts
      }
      if (!matches) {
        throw new SettingsValidationError(
          '本地模型端口白名单已由部署环境或配置文件锁定，不能在页面覆盖',
          'web',
          'local-model-ports',
        )
      }
    } else {
      parseLocalModelAllowedPorts(draft.localModelAllowedPorts)
    }
    const savedHosts = draft.deploymentPolicy.values.private_model_hosts || []
    if (['environment', 'file'].includes(draft.deploymentPolicy.sources.private_model_hosts || '')) {
      let matchesHosts = false
      try {
        matchesHosts = JSON.stringify(parsePrivateModelHosts(draft.privateModelHostsText)) === JSON.stringify(savedHosts)
      } catch {
        matchesHosts = draft.privateModelHostsText.trim() === savedHosts.join('\n')
      }
      if (!matchesHosts) {
        throw new SettingsValidationError(
          '内网私有主机列表已由部署环境或配置文件锁定，不能在页面覆盖',
          'web',
          'private-model-hosts',
        )
      }
    } else {
      parsePrivateModelHosts(draft.privateModelHostsText)
    }
    const savedTrusted = draft.deploymentPolicy.values.extension_trusted_networks || []
    if (['environment', 'file'].includes(draft.deploymentPolicy.sources.extension_trusted_networks || '')) {
      let matchesTrusted = false
      try {
        matchesTrusted = JSON.stringify(parseTrustedNetworks(draft.extensionTrustedNetworksText)) === JSON.stringify(savedTrusted)
      } catch {
        matchesTrusted = draft.extensionTrustedNetworksText.trim() === savedTrusted.join('\n')
      }
      if (!matchesTrusted) {
        throw new SettingsValidationError(
          '可信内网网段与域名后缀已由部署环境或配置文件锁定，不能在页面覆盖',
          'web',
          'extension-trusted-networks',
        )
      }
    } else {
      parseTrustedNetworks(draft.extensionTrustedNetworksText)
    }
    for (const [text, key, field] of [[draft.extensionOriginText, 'extension_private_origins', 'extension-origins'],
      [draft.webOriginText, 'web_private_origins', 'web-origins']] as const) {
      const values = lines(text)
      if (values.length > 64) throw new SettingsValidationError('每类例外最多 64 项', 'web', field)
      if (['environment', 'file'].includes(draft.deploymentPolicy.sources[key]) &&
        JSON.stringify(values) !== JSON.stringify(draft.deploymentPolicy.values[key])) {
        throw new SettingsValidationError('此字段由部署配置锁定，请修改对应环境变量或配置文件', 'web', field)
      }
      const seen = new Set<string>()
      for (const value of values) {
        let parsed: URL
        try { parsed = new URL(value) } catch { throw new SettingsValidationError('请输入准确的 http(s)://主机[:端口] 来源', 'web', field) }
        // Chromium can serialize a literal wildcard as %2A in hostname, unlike
        // Node's URL parser. Validate raw input as well as the parsed authority.
        if (value.length > 2048 || !/^https?:\/\/[^/?#]+\/?$/i.test(value) || /[*%@\\\s]/.test(value) || !['https:', 'http:'].includes(parsed.protocol) || parsed.username || parsed.password || parsed.search || parsed.hash ||
          !parsed.hostname || parsed.hostname.includes('*') || !['', '/'].includes(parsed.pathname) ||
          parsed.port === '0' ||
          (key === 'web_private_origins' && (parsed.protocol !== 'https:' || (parsed.port && parsed.port !== '443')))) {
          throw new SettingsValidationError('来源不能包含路径、凭据、查询或通配符；网页仅允许 HTTPS / 443', 'web', field)
        }
        if (key === 'web_private_origins' && !settingsDomain(parsed.hostname, true)) throw new SettingsValidationError('网页例外必须使用完整域名，不支持 IP、单标签主机及 .local/.internal/.localhost 域名', 'web', field)
        const canonical = `${parsed.protocol}//${parsed.hostname.toLowerCase().replace(/\.+$/, '')}${parsed.port ? ':' + parsed.port : ''}`
        if (seen.has(canonical)) throw new SettingsValidationError('准确来源不能重复（默认端口和尾斜杠按同一来源计算）', 'web', field)
        seen.add(canonical)
      }
    }
  }
}

export class SettingsRequestError extends Error {
  status: number
  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }
}

export async function settingsRequest<T>(url: string, options: RequestInit = {}, fetcher: typeof fetch = fetch): Promise<T> {
  const controller = new AbortController()
  const abort = () => controller.abort()
  if (options.signal?.aborted) controller.abort()
  options.signal?.addEventListener('abort', abort, { once: true })
  const timer = setTimeout(abort, 30000)
  try {
    const response = await fetcher(url, { ...options, signal: controller.signal })
    const data = await response.json().catch(() => null)
    if (!response.ok || !data) {
      const detail = data?.detail
      const message = typeof detail === 'string' ? detail : Array.isArray(detail)
        ? detail.map((entry) => entry?.msg || '参数无效').join('；') : `请求失败（HTTP ${response.status}）`
      throw new SettingsRequestError(message, response.status)
    }
    return data as T
  } catch (cause) {
    if (controller.signal.aborted && !options.signal?.aborted) {
      throw new Error('请求超时，请重新载入核对服务器上的保存结果')
    }
    throw cause
  } finally {
    clearTimeout(timer)
    options.signal?.removeEventListener('abort', abort)
  }
}

export type SaveSettingsOptions = {
  model: LLMConfigData
  savedModel: LLMConfigData
  apiKey: string
  embeddingApiKey?: string
  rerankApiKey?: string
  visionApiKey?: string
  catalog: CapabilityCatalog
  draft: CapabilityDraft
  signal: AbortSignal
  onPolicySaved: (catalog: CapabilityCatalog) => void
  onModelSaved: (model: LLMConfigData) => void
  onDeploymentSaved?: (network: DeploymentNetwork) => void
  fetcher?: typeof fetch
  activate?: boolean
  forceModelWrite?: boolean
  skipModelWrite?: boolean
}

export class SettingsSaveError extends Error {
  page: SettingsPage
  partial: boolean
  conflict: boolean
  constructor(cause: unknown, page: SettingsPage, partial: boolean, completed: string[] = []) {
    const detail = cause instanceof Error ? cause.message : '网络异常'
    super(`${partial ? `${completed.length ? completed.join('、') : '能力与网络访问'}已保存；` : ''}${page === 'model' ? '模型配置' : page === 'web' ? '部署网络配置' : '能力与网络访问'}保存失败：${detail}。未完成的更改已保留。`)
    this.page = page
    this.partial = partial
    this.conflict = cause instanceof SettingsRequestError && cause.status === 409
  }
}

// The credential file and scoped SQLite policy have separate persistence boundaries.
// Validate everything first, check policy CAS first, and acknowledge each confirmed write.
// A later model failure must never erase the remaining draft or pretend to roll back SQLite.
export async function saveSettings(options: SaveSettingsOptions) {
  const { model, savedModel, apiKey, embeddingApiKey, rerankApiKey, visionApiKey, catalog, draft, signal, onPolicySaved, onModelSaved, onDeploymentSaved, fetcher } = options
  const extraKeys = { embeddingApiKey, rerankApiKey, visionApiKey }
  if (options.skipModelWrite) {
    validateSettings(savedModel, catalog, draft, '', undefined)
  } else {
    validateSettings(model, catalog, draft, apiKey, extraKeys)
  }
  let policySaved = false
  const completed: string[] = []
  let page: SettingsPage = 'capabilities'
  try {
    if (policyChanged(catalog, draft)) {
      const next = await settingsRequest<CapabilityCatalog>('/api/agent/capabilities', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, signal,
        body: JSON.stringify({ expected_version: catalog.version, catalog_version: catalog.catalog_version,
          disabled_ids: draft.disabledIds, enabled_ids: draft.enabledIds, web_fetch: draftWebPolicy(draft),
          extension_network: draftExtensionPolicy(draft), browser: draftBrowserPolicy(draft) }),
      }, fetcher)
      if (signal.aborted) return
      onPolicySaved(next)
      policySaved = true
      completed.push('能力与网络访问')
    }
    page = 'web'
    if (deploymentChanged(catalog, draft) && draft.deploymentPolicy) {
      const next = await settingsRequest<DeploymentNetwork>('/api/agent/network/deployment', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, signal,
        body: JSON.stringify({ expected_version: draft.deploymentPolicy.version,
          extension_private_origins: lines(draft.extensionOriginText),
          extension_trusted_networks: parseTrustedNetworks(draft.extensionTrustedNetworksText),
          web_private_origins: lines(draft.webOriginText),
          allow_proxy_fake_ip: draft.allowProxyFakeIp,
          local_model_allowed_ports: parseLocalModelAllowedPorts(draft.localModelAllowedPorts),
          private_model_hosts: parsePrivateModelHosts(draft.privateModelHostsText) }),
      }, fetcher)
      if (signal.aborted) return
      onDeploymentSaved?.(next)
      policySaved = true
      completed.push('部署网络例外')
    }
    page = 'model'
    if (!options.skipModelWrite && (options.forceModelWrite || modelChanged(model, savedModel, apiKey, extraKeys))) {
      const mv = modelValues(model)
      const next = await settingsRequest<{ success: boolean; config: LLMConfigData }>('/api/agent/config', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, signal,
        body: JSON.stringify({
          ...mv,
          embedding: {
            ...mv.embedding,
            api_key: embeddingApiKey?.trim() || undefined,
          },
          rerank: {
            ...mv.rerank,
            api_key: rerankApiKey?.trim() || undefined,
          },
          vision: {
            ...mv.vision,
            api_key: visionApiKey?.trim() || undefined,
          },
          api_key: apiKey.trim() || undefined,
          ...(options.activate === false ? { activate: false } : {}),
        }),
      }, fetcher)
      if (signal.aborted) return
      if (!next.success || !next.config) throw new Error('服务端未确认保存结果')
      onModelSaved(next.config)
    }
  } catch (cause) {
    if (!signal.aborted) throw new SettingsSaveError(cause, page, policySaved, completed)
  }
}
