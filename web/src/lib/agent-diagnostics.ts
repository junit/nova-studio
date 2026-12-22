export interface DiagnosticContext {
  botId: string
  botName?: string
  messageId: string
  persistedMessageId?: string
  runId?: string
  model?: string
  timestamp?: string
  streamStatus?: string
}

/**
 * 生成单行排障定位信息，适配单流 + 话题分段交互模型：
 * 用户点一下即可把 bot / message / run / model 准确发给开发者或排查工具。
 */
export function formatMessageDiagnostics(ctx: DiagnosticContext): string {
  const parts: string[] = []
  const botLabel = ctx.botName ? `${ctx.botId} (${ctx.botName})` : ctx.botId
  parts.push(`bot=${botLabel}`)
  parts.push(`msg=${ctx.persistedMessageId || ctx.messageId}`)
  if (ctx.runId) parts.push(`run=${ctx.runId}`)
  if (ctx.model) parts.push(`model=${ctx.model}`)
  if (ctx.streamStatus && ctx.streamStatus !== 'done') parts.push(`status=${ctx.streamStatus}`)
  if (ctx.timestamp) parts.push(`time=${ctx.timestamp}`)
  return parts.join(' | ')
}
