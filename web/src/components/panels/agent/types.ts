import type { ResolvedCommand } from '@/lib/slash-commands'
import type { AgentQuestionData } from '@/lib/agent-questions'
import type { AgentSecureFormData } from '@/lib/agent-secure-forms'
import type { OrchestrationEvent } from '@/components/agent/AgentTopologyViewer'
import type { ApprovalData } from './ConsentGateCard'

export interface AttachmentData {
  id: string
  name: string
  saved_name?: string
  size: number
  size_formatted?: string
  type: string
  category?: string
  path: string
  url?: string
  data_url?: string
  summary?: string
  preview?: string
  meta?: Record<string, unknown>
}

export interface StepMetricItem {
  step: number
  ttft_ms?: number | null
  llm_ms?: number
  tool_ms?: number
  prompt_tokens?: number
  cached_input_tokens?: number
  output_tokens?: number
  prefix_diverged_at?: string | null
}

export interface CacheEconomicsSummary {
  total_input_tokens?: number
  total_cached_tokens?: number
  cache_hit_ratio?: number
  estimated_saved_ratio?: number
  divergence_count?: number
  divergence_events?: Array<{ step: number; diverged_at: string }>
  keep_alive_worthwhile?: boolean
}

export interface MessageMetrics {
  elapsed_seconds?: number
  input_tokens?: number
  output_tokens?: number
  cached_input_tokens?: number
  cache_hit_ratio?: number
  cache_economics?: CacheEconomicsSummary
  total_tokens?: number
  ttft_ms?: number | null
  llm_seconds?: number
  tool_seconds?: number
  token_scale?: number
  steps?: StepMetricItem[]
  code_executions?: number
  model?: string
  context_usage?: {
    prompt_tokens?: number
    context_window?: number
    ratio?: number
  }
}

export interface PlanTodoItem {
  id: string
  content: string
  status: 'pending' | 'in_progress' | 'completed' | 'cancelled'
  note?: string
}

export interface BrowserEventItem {
  step?: number
  action: string
  status?: string
  url?: string
  title?: string
  screenshot_file?: string
  quarantine_id?: string
  live_session_id?: string
  blocked?: boolean
  closed?: boolean
  error?: string
}

export interface CitationItem {
  citation: string
  doc_name: string
  chunk_index?: number
  title?: string
  content: string
  score?: number
  retrieval_mode?: string
  doc_id?: string
  kb_scope?: 'private' | 'shared' | string
  kb_id?: string
  kb_name?: string
  verified_in_answer?: boolean
}

export interface CitationAudit {
  referenced_count: number
  verified_count: number
  unverified_count: number
  unverified_refs: string[]
}

export interface ChatMetadata {
  command?: ResolvedCommand
  persisted_message_id?: string
  orchestrations?: OrchestrationEvent[]
  browser_events?: BrowserEventItem[]
  citations?: CitationItem[]
  citation_audit?: CitationAudit
  read_only_mode?: boolean
  plan?: PlanTodoItem[]
  metrics?: MessageMetrics
  interrupted?: boolean
  error?: string
  [key: string]: unknown
}

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant' | 'system'
  content: string
  attachments?: AttachmentData[]
  thought?: string
  codeBlocks?: Array<{
    step: number
    code: string
    status?: 'running' | 'success' | 'error'
  }>
  executionLogs?: Array<{
    step: number
    output: string
    status?: 'running' | 'success' | 'error'
    kind?: string
    duration_s?: number
  }>
  pendingApproval?: ApprovalData
  questionCards?: AgentQuestionData[]
  secureFormCards?: AgentSecureFormData[]
  toolCalls?: Array<{ step: number; output: string }>
  orchestrations?: any[]
  browserEvents?: BrowserEventItem[]
  citations?: CitationItem[]
  citationAudit?: CitationAudit
  plan?: PlanTodoItem[]
  queuedSteers?: string[]
  queuedFollowUps?: string[]
  metadata?: ChatMetadata
  isStreaming?: boolean
  streamStatus?:
    | 'thinking'
    | 'coding'
    | 'executing'
    | 'answering'
    | 'done'
    | 'error'
    | 'waiting_approval'
    | 'waiting_oauth'
    | 'waiting_input'
  currentStep?: number
  startTime?: number
  elapsedSeconds?: number
  timestamp?: string
}

export interface ResumableCheckpoint {
  checkpoint_id: string
  run_id: string
  bot_id: string
  step_number: number
  boundary_kind: string
  side_effect_safe: boolean
  version: number
  status: string
  resume_action: string
  retry_after?: number
  resume_at?: number | null
  task_preview?: string
  updated_at?: number
}

export interface ActiveRunSummary {
  run_id: string
  bot_id: string
  status: 'running' | 'done' | 'error' | 'stopped'
  stream_status?: ChatMessage['streamStatus']
  start_time?: number
  elapsed_seconds?: number
  current_step?: number
  user_message?: string
  pending_approval?: ApprovalData
  pending_question?: AgentQuestionData
  browser_events?: BrowserEventItem[]
}

export interface EvolutionProposalEvalGate {
  passed?: boolean
  mode?: 'static_only' | 'static_and_eval' | string
  ast_ok?: boolean
  security_risk_level?: string
  baseline_pass_rate?: number | null
  candidate_pass_rate?: number | null
  baseline_avg_steps?: number | null
  candidate_avg_steps?: number | null
  cases_evaluated?: number
  reasons?: string[]
}

export interface EvolutionProposalItem {
  proposal_id: string
  bot_id: string
  topic_id?: string
  proposal_kind: 'create' | 'revise'
  target_skill_name?: string
  draft?: {
    name?: string
    description?: string
    python_code?: string
    input_schema?: Record<string, unknown>
    schema_format?: string
  }
  eval_gate?: EvolutionProposalEvalGate
  status: 'pending' | 'accepted' | 'dismissed' | 'rejected_by_eval' | string
  created_at?: number
  updated_at?: number
}

export interface MemoryConsolidationReport {
  before_count: number
  after_count: number
  l1_deduped: number
  l1_expired: number
  l2_clustered: number
  l3_merged: number
  l3_backed_off: boolean
  deleted_keys: string[]
  updated_keys: string[]
  dry_run?: boolean
  history_id?: string
  undoable?: boolean
}

export interface MemoryConsolidationHistoryItem {
  history_id: string
  bot_id?: string
  status: 'applied' | 'undone' | string
  created_at: number
  undone_at?: number
  summary?: Partial<MemoryConsolidationReport>
}

export interface PatrolConfig {
  bot_id: string
  enabled: boolean
  interval_minutes: number
  focus: string
  last_run_at: number
  next_run_at: number
  last_status: string
  last_error: string
}

export interface ProactiveSuggestionItem {
  suggestion_id: string
  bot_id: string
  title: string
  why: string
  ask: string
  severity: 'info' | 'warning' | 'urgent' | string
  status: 'open' | 'started' | 'dismissed' | string
  created_at: number
}
