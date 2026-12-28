export interface RewindMessageLike {
  id: string
  role: string
  content: string
  timestamp?: string
  attachments?: Array<{ id?: string; name?: string }>
  metadata?: {
    persisted_message_id?: string
    command?: { id?: string; name?: string }
  }
}

export interface RewindSnapshotLike {
  snapshot_id: string
  label?: string
  kind?: string
  tree_id?: string
  summary?: { changed_files?: number }
  created_at: number
}

export interface RewindTurnEntry {
  turnIndex: number
  turnsFromEnd: number
  messageIndex: number
  messageId: string
  persistedMessageId: string
  content: string
  timestamp?: string
  attachmentCount: number
  replyPreview: string
  removedCount: number
  removedTurnCount: number
  turnMessageCount: number
}

export function buildRewindTimeline<T extends RewindMessageLike>(
  messages: readonly T[],
): RewindTurnEntry[] {
  const userIndices: number[] = []
  for (let i = 0; i < messages.length; i += 1) {
    if (messages[i]?.role === 'user') {
      userIndices.push(i)
    }
  }
  const totalUserTurns = userIndices.length
  if (totalUserTurns === 0) return []

  const entries: RewindTurnEntry[] = userIndices.map((messageIndex, idx) => {
    const msg = messages[messageIndex]
    const turnIndex = idx + 1
    const turnsFromEnd = totalUserTurns - idx
    let endIdx = messageIndex
    let replyPreview = ''
    while (endIdx + 1 < messages.length && messages[endIdx + 1]?.role === 'assistant') {
      endIdx += 1
      if (!replyPreview) {
        const text = String(messages[endIdx]?.content || '').replace(/\s+/g, ' ').trim()
        if (text) {
          replyPreview = text.length > 120 ? `${text.slice(0, 120)}…` : text
        }
      }
    }
    const persistedMessageId =
      typeof msg.metadata?.persisted_message_id === 'string' && msg.metadata.persisted_message_id
        ? msg.metadata.persisted_message_id
        : msg.id
    return {
      turnIndex,
      turnsFromEnd,
      messageIndex,
      messageId: msg.id,
      persistedMessageId,
      content: String(msg.content || ''),
      timestamp: msg.timestamp,
      attachmentCount: Array.isArray(msg.attachments) ? msg.attachments.length : 0,
      replyPreview,
      removedCount: messages.length - messageIndex,
      removedTurnCount: totalUserTurns - idx,
      turnMessageCount: endIdx - messageIndex + 1,
    }
  })

  return entries.reverse()
}

export function findMatchingSnapshotForTurn<S extends RewindSnapshotLike>(
  turnTimestamp: string | undefined,
  snapshots: readonly S[],
): S | null {
  if (!turnTimestamp || snapshots.length === 0) return null
  const parsedMs = Date.parse(turnTimestamp)
  if (!Number.isFinite(parsedMs)) return null
  const cutoffTs = parsedMs / 1000
  let best: S | null = null
  let bestCreatedAt = -Infinity
  for (const snap of snapshots) {
    const createdAt = Number(snap?.created_at ?? NaN)
    if (!Number.isFinite(createdAt)) continue
    if (createdAt <= cutoffTs + 1.0 && createdAt >= bestCreatedAt) {
      best = snap
      bestCreatedAt = createdAt
    }
  }
  return best
}

export function resolveInitialRewindSelection(
  entries: readonly RewindTurnEntry[],
  opts?: { messageId?: string; turnsBack?: number },
): RewindTurnEntry | null {
  if (entries.length === 0) return null
  const targetId = String(opts?.messageId || '').trim()
  if (targetId) {
    const matched = entries.find(
      (entry) => entry.persistedMessageId === targetId || entry.messageId === targetId,
    )
    if (matched) return matched
  }
  const rawTurns = opts?.turnsBack ?? 1
  const clampedTurns = Math.max(1, Math.min(Math.trunc(Number(rawTurns) || 1), entries.length))
  return entries.find((entry) => entry.turnsFromEnd === clampedTurns) || entries[0]
}
