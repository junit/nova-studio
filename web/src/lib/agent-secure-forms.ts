// Pure state helpers for HITL secure_form cards (direct encrypted credential submission).
// Kept free of React so they run cleanly under `node --experimental-strip-types --test`.

export interface AgentSecureFormField {
  name: string
  label: string
  description?: string
  placeholder?: string
  required: boolean
  secret: boolean
}

export type AgentSecureFormStatus = 'pending' | 'submitted' | 'cancelled' | 'expired' | 'closed'

export type AgentSecureFormTargetKind = 'skill_env' | 'mcp_secret' | 'bot_secret'

export interface AgentSecureFormData {
  run_id?: string
  checkpoint_id?: string
  form_id: string
  title: string
  description?: string
  target_kind: AgentSecureFormTargetKind
  target_id?: string
  fields: AgentSecureFormField[]
  timeout_seconds?: number
  deadline?: number
  status: AgentSecureFormStatus
  saved_fields?: string[]
}

export const SECURE_FORM_STATUS_LABELS: Record<AgentSecureFormStatus, string> = {
  pending: '待安全填写',
  submitted: '已加密保存',
  cancelled: '已取消',
  expired: '已超时',
  closed: '已关闭',
}

export function targetKindLabel(targetKind: string): string {
  if (targetKind === 'skill_env') return '技能环境变量'
  if (targetKind === 'mcp_secret') return 'MCP 个人凭据'
  return '会话加密密钥'
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : {}
}

function normalizeFields(raw: unknown): AgentSecureFormField[] {
  if (!Array.isArray(raw)) return []
  return raw.flatMap((entry) => {
    const item = asRecord(entry)
    const name = typeof item.name === 'string' ? item.name.trim() : ''
    const label = typeof item.label === 'string' ? item.label.trim() : ''
    if (!name || !label) return []
    return [{
      name,
      label,
      description: typeof item.description === 'string' ? item.description : '',
      placeholder: typeof item.placeholder === 'string' ? item.placeholder : '',
      required: item.required !== false,
      secret: item.secret !== false,
    }]
  })
}

function normalizeTargetKind(raw: unknown): AgentSecureFormTargetKind {
  if (raw === 'skill_env' || raw === 'mcp_secret' || raw === 'bot_secret') return raw
  return 'bot_secret'
}

function normalizeStatus(raw: unknown): AgentSecureFormStatus {
  if (raw === 'pending' || raw === 'submitted' || raw === 'cancelled' || raw === 'expired' || raw === 'closed') {
    return raw
  }
  return 'pending'
}

/** Build card state from a `secure_form_required` event or checkpoint API item. */
export function receiveSecureForm(payload: unknown, now: number = Date.now()): AgentSecureFormData | null {
  const data = asRecord(payload)
  const formId = typeof data.form_id === 'string' ? data.form_id.trim() : ''
  if (!formId) return null
  const fields = normalizeFields(data.fields)
  if (fields.length === 0) return null
  const timeout = typeof data.timeout_seconds === 'number' ? data.timeout_seconds : undefined
  const remaining = typeof data.remaining_seconds === 'number' ? data.remaining_seconds : timeout
  const expiresAtSec = typeof data.expires_at === 'number' && data.expires_at > 0 ? data.expires_at : undefined
  const deadline = expiresAtSec
    ? expiresAtSec * 1000
    : (typeof remaining === 'number' && remaining > 0 ? now + remaining * 1000 : undefined)
  return {
    form_id: formId,
    run_id: typeof data.run_id === 'string' ? data.run_id : undefined,
    checkpoint_id: typeof data.checkpoint_id === 'string' ? data.checkpoint_id : undefined,
    title: typeof data.title === 'string' && data.title.trim() ? data.title.trim() : '安全凭据填写',
    description: typeof data.description === 'string' ? data.description : '',
    target_kind: normalizeTargetKind(data.target_kind),
    target_id: typeof data.target_id === 'string' ? data.target_id : '',
    fields,
    timeout_seconds: timeout,
    deadline,
    status: normalizeStatus(data.status),
    saved_fields: Array.isArray(data.saved_fields)
      ? data.saved_fields.filter((item): item is string => typeof item === 'string')
      : [],
  }
}

export function upsertSecureForm(
  list: AgentSecureFormData[] | undefined,
  form: AgentSecureFormData,
): AgentSecureFormData[] {
  const current = list ?? []
  const idx = current.findIndex((item) => item.form_id === form.form_id)
  if (idx === -1) return [...current, form]
  const next = [...current]
  next[idx] = { ...current[idx], ...form }
  return next
}

export function applySecureFormResolution(
  form: AgentSecureFormData,
  payload: unknown,
): AgentSecureFormData {
  const data = asRecord(payload)
  const savedFields = Array.isArray(data.saved_fields)
    ? data.saved_fields.filter((item): item is string => typeof item === 'string')
    : form.saved_fields
  return {
    ...form,
    status: normalizeStatus(data.status),
    saved_fields: savedFields,
  }
}

export function closePendingSecureForms(
  list: AgentSecureFormData[] | undefined,
  status: AgentSecureFormStatus = 'closed',
  exceptFormId?: string,
): AgentSecureFormData[] | undefined {
  if (!list) return list
  return list.map((item) =>
    item.status === 'pending' && item.form_id !== exceptFormId
      ? { ...item, status }
      : item,
  )
}

export function canSubmitSecureForm(
  values: Record<string, string>,
  fields: AgentSecureFormField[],
): boolean {
  if (fields.length === 0) return false
  let hasAnyNonEmpty = false
  for (const field of fields) {
    const val = values[field.name] ?? ''
    if (val.trim().length > 0) hasAnyNonEmpty = true
    if (field.required && val.trim().length === 0) return false
  }
  return hasAnyNonEmpty
}
