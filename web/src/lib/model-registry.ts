import { authHeaders } from '@/lib/auth'
import type { ApiProtocol, ReasoningEffort } from '@/components/panels/agent/drawer/types'

export type ModelKind = 'chat' | 'embedding' | 'rerank' | 'vision'

export interface ProviderPresetItem {
  id: string
  name: string
  default_base_url: string
  default_model: string
  models: string[]
  requires_api_key?: boolean
}

export interface ModelChannelItem {
  id: string
  name: string
  provider_type: string
  base_url: string
  api_key_masked: string
  has_api_key: boolean
  api_protocol: ApiProtocol
  is_builtin: boolean
  models_count: number
}

export interface RegisteredModelItem {
  id: string
  channel_id: string
  channel_name: string
  provider_type: string
  model_name: string
  display_name: string
  kind: ModelKind
  enabled: boolean
  context_window: number | null
  supports_vision: boolean
  supports_reasoning: boolean
  api_protocol: '' | ApiProtocol
  description: string
  default_roles: string[]
}

export interface ModelRoleDefaultsData {
  chat_model_id: string
  summary_model_id: string
  fallback_model_ids: string[]
  embedding_model_id: string
  embedding_enabled: boolean
  rerank_model_id: string
  rerank_enabled: boolean
  rerank_top_n: number
  vision_model_id: string
  vision_enabled: boolean
}

export interface ModelRuntimeParamsData {
  temperature: number
  reasoning_effort: ReasoningEffort
  max_steps: number
  context_budget: number
  max_context_turns: number
  topic_idle_timeout_minutes: number
}

export interface ModelRegistrySnapshot {
  channels: ModelChannelItem[]
  models: RegisteredModelItem[]
  role_defaults: ModelRoleDefaultsData
  runtime_params: ModelRuntimeParamsData
  provider_presets: ProviderPresetItem[]
}

export interface DiscoveredModelCandidate {
  model_name: string
  kind: ModelKind
  supports_vision: boolean
  supports_reasoning: boolean
  context_window: number | null
  already_registered: boolean
}

export interface ModelUsageInfo {
  in_use: boolean
  roles: string[]
  bots: Array<{ id: string; name: string }>
}

export interface AvailableChatModel {
  id: string
  channel_id: string
  channel_name: string
  provider: string
  provider_type: string
  model_name: string
  display_name: string
  context_window: number | null
  supports_vision: boolean
  supports_reasoning: boolean
  is_default: boolean
}

export const MODEL_KIND_LABELS: Record<ModelKind, string> = {
  chat: '对话',
  embedding: '向量',
  rerank: '重排',
  vision: '视觉',
}

export const MODEL_KIND_BADGE_CLASSES: Record<ModelKind, string> = {
  chat: 'bg-blue-50 text-blue-700 border-blue-200/80 dark:bg-blue-950/40 dark:text-blue-300 dark:border-blue-900/60',
  embedding: 'bg-emerald-50 text-emerald-700 border-emerald-200/80 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-900/60',
  rerank: 'bg-amber-50 text-amber-700 border-amber-200/80 dark:bg-amber-950/40 dark:text-amber-300 dark:border-amber-900/60',
  vision: 'bg-violet-50 text-violet-700 border-violet-200/80 dark:bg-violet-950/40 dark:text-violet-300 dark:border-violet-900/60',
}

export const MODELS_UPDATED_EVENT = 'nova:models-updated'

export function emitModelsUpdated(): void {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(MODELS_UPDATED_EVENT))
  }
}

export function formatContextWindow(tokens?: number | null): string {
  if (!tokens || tokens <= 0) return ''
  if (tokens >= 1_000_000) {
    const val = tokens / 1_000_000
    return `${Number.isInteger(val) ? val : val.toFixed(1)}M`
  }
  if (tokens >= 1000) {
    const val = Math.round(tokens / 1000)
    return `${val}K`
  }
  return String(tokens)
}

export function modelLabel(item: { display_name?: string; model_name: string }): string {
  return (item.display_name || '').trim() || item.model_name
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      ...authHeaders(),
      ...(init?.headers || {}),
    },
  })
  const data = await res.json().catch(() => ({}))
  if (!res.ok) {
    const err = new Error(typeof data?.detail === 'string' ? data.detail : `HTTP ${res.status}`) as Error & {
      status?: number
      usage?: ModelUsageInfo
    }
    err.status = res.status
    if (data?.usage) err.usage = data.usage
    throw err
  }
  return data as T
}

export function fetchModelRegistry(): Promise<ModelRegistrySnapshot> {
  return requestJson<ModelRegistrySnapshot>('/api/agent/models/registry')
}

export async function createModelChannel(payload: {
  id?: string
  name: string
  provider_type: string
  base_url: string
  api_key?: string
  api_protocol: ApiProtocol
}): Promise<{ success: boolean; channel_id: string; registry: ModelRegistrySnapshot }> {
  const res = await requestJson<{ success: boolean; channel_id: string; registry: ModelRegistrySnapshot }>(
    '/api/agent/models/channels',
    { method: 'POST', body: JSON.stringify(payload) },
  )
  emitModelsUpdated()
  return res
}

export async function updateModelChannel(
  channelId: string,
  payload: {
    name: string
    provider_type: string
    base_url: string
    api_key?: string
    clear_api_key?: boolean
    api_protocol: ApiProtocol
  },
): Promise<{ success: boolean; channel_id: string; registry: ModelRegistrySnapshot }> {
  const res = await requestJson<{ success: boolean; channel_id: string; registry: ModelRegistrySnapshot }>(
    `/api/agent/models/channels/${encodeURIComponent(channelId)}`,
    { method: 'PUT', body: JSON.stringify(payload) },
  )
  emitModelsUpdated()
  return res
}

export async function deleteModelChannel(
  channelId: string,
): Promise<{ success: boolean; registry: ModelRegistrySnapshot }> {
  const res = await requestJson<{ success: boolean; registry: ModelRegistrySnapshot }>(
    `/api/agent/models/channels/${encodeURIComponent(channelId)}`,
    { method: 'DELETE' },
  )
  emitModelsUpdated()
  return res
}

export function discoverChannelModels(
  channelId: string,
): Promise<{ success: boolean; models: DiscoveredModelCandidate[]; message: string }> {
  return requestJson(`/api/agent/models/channels/${encodeURIComponent(channelId)}/discover`, {
    method: 'POST',
  })
}

export function discoverDraftChannelModels(payload: {
  provider_type: string
  base_url: string
  api_key?: string
  api_protocol: ApiProtocol
}): Promise<{ success: boolean; models: DiscoveredModelCandidate[]; message: string }> {
  return requestJson('/api/agent/models/channels/discover', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function testModelChannel(
  channelId: string,
  modelName?: string,
): Promise<{ success: boolean; message?: string; error?: string; response?: string }> {
  return requestJson(`/api/agent/models/channels/${encodeURIComponent(channelId)}/test`, {
    method: 'POST',
    body: JSON.stringify(modelName ? { model_name: modelName } : {}),
  })
}

export async function createRegisteredModel(payload: {
  channel_id: string
  model_name: string
  display_name?: string
  kind: ModelKind
  enabled?: boolean
  context_window?: number | null
  supports_vision?: boolean
  supports_reasoning?: boolean
  api_protocol?: '' | ApiProtocol
  description?: string
  set_as_default_chat?: boolean
}): Promise<{ success: boolean; model_id: string; registry: ModelRegistrySnapshot }> {
  const res = await requestJson<{ success: boolean; model_id: string; registry: ModelRegistrySnapshot }>(
    '/api/agent/models/items',
    { method: 'POST', body: JSON.stringify(payload) },
  )
  emitModelsUpdated()
  return res
}

export async function batchCreateRegisteredModels(payload: {
  channel_id: string
  items: Array<{
    model_name: string
    display_name?: string
    kind: ModelKind
    context_window?: number | null
    supports_vision?: boolean
    supports_reasoning?: boolean
    api_protocol?: '' | ApiProtocol
  }>
  set_as_default_chat?: boolean
}): Promise<{ success: boolean; created: number; skipped: number; registry: ModelRegistrySnapshot }> {
  const res = await requestJson<{
    success: boolean
    created: number
    skipped: number
    registry: ModelRegistrySnapshot
  }>('/api/agent/models/items/batch', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
  emitModelsUpdated()
  return res
}

export async function updateRegisteredModel(
  modelId: string,
  payload: {
    channel_id: string
    model_name: string
    display_name?: string
    kind: ModelKind
    enabled: boolean
    context_window?: number | null
    supports_vision?: boolean
    supports_reasoning?: boolean
    api_protocol?: '' | ApiProtocol
    description?: string
  },
): Promise<{ success: boolean; model_id: string; registry: ModelRegistrySnapshot }> {
  const res = await requestJson<{ success: boolean; model_id: string; registry: ModelRegistrySnapshot }>(
    `/api/agent/models/items/${encodeURIComponent(modelId)}`,
    { method: 'PUT', body: JSON.stringify(payload) },
  )
  emitModelsUpdated()
  return res
}

export async function deleteRegisteredModel(
  modelId: string,
): Promise<{ success: boolean; registry: ModelRegistrySnapshot }> {
  const res = await requestJson<{ success: boolean; registry: ModelRegistrySnapshot }>(
    `/api/agent/models/items/${encodeURIComponent(modelId)}`,
    { method: 'DELETE' },
  )
  emitModelsUpdated()
  return res
}

export function testRegisteredModel(
  modelId: string,
): Promise<{ success: boolean; message?: string; error?: string; response?: string }> {
  return requestJson(`/api/agent/models/items/${encodeURIComponent(modelId)}/test`, {
    method: 'POST',
  })
}

export async function updateModelDefaults(
  payload: Partial<ModelRoleDefaultsData> & Partial<ModelRuntimeParamsData>,
): Promise<{ success: boolean; registry: ModelRegistrySnapshot }> {
  const res = await requestJson<{ success: boolean; registry: ModelRegistrySnapshot }>(
    '/api/agent/models/defaults',
    { method: 'PUT', body: JSON.stringify(payload) },
  )
  emitModelsUpdated()
  return res
}
