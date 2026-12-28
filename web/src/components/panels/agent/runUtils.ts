export function executionStatus(
  status: unknown,
  allowRunning = false,
): 'running' | 'success' | 'error' {
  if (status === 'error' || status === 'failed') return 'error'
  return allowRunning && status === 'running' ? 'running' : 'success'
}

export function mapHistoryEntryToChatMessage(
  history: any,
  options?: { forceDoneStatus?: boolean },
): any {
  const metadata = history?.metadata || {}
  return {
    id: history?.id || `msg-${Math.random()}`,
    role: history?.role,
    content: history?.content,
    attachments: metadata.attachments || [],
    thought: metadata.thought || '',
    codeBlocks: (metadata.code_blocks || []).map((code: any) => ({
      ...code,
      status: executionStatus(code.status),
    })),
    executionLogs: (metadata.execution_logs || []).map((log: any) => ({
      ...log,
      status: executionStatus(log.status),
    })),
    toolCalls: metadata.tool_calls || [],
    orchestrations: metadata.orchestrations || [],
    browserEvents: metadata.browser_events || [],
    citations: metadata.citations || [],
    citationAudit: metadata.citation_audit,
    plan: metadata.plan || [],
    metadata,
    timestamp: history?.timestamp,
    isStreaming: false,
    streamStatus: options?.forceDoneStatus
      ? ('done' as const)
      : metadata.interrupted || metadata.error
      ? ('error' as const)
      : ('done' as const),
  }
}
