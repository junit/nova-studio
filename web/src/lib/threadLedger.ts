/**
 * Client-side thread state reconciliation ledger.
 *
 * Uses a monotonic logical clock so stale HTTP history snapshots never drop
 * freshly sent/streamed messages, resurrect tombstoned messages, or overwrite
 * cleared threads — even when events occur within the same millisecond.
 */

export interface ReconcilableMessage {
  id: string
  role?: string
  content?: string
  isStreaming?: boolean
  pendingApproval?: { decision?: string } | null
  metadata?: { persisted_message_id?: string; [key: string]: unknown }
}

export interface ThreadBotLedger {
  liveWrites: Map<string, number>
  tombstones: Map<string, number>
  entryFence: number
}

export interface ThreadLedgerState {
  clock: number
  bots: Map<string, ThreadBotLedger>
}

const MAX_ENTRIES_PER_BOT = 500

export function createThreadLedger(): ThreadLedgerState {
  return {
    clock: 0,
    bots: new Map(),
  }
}

export function nextLedgerTick(ledger: ThreadLedgerState): number {
  ledger.clock += 1
  return ledger.clock
}

function getOrCreateBotLedger(ledger: ThreadLedgerState, botId: string): ThreadBotLedger {
  let entry = ledger.bots.get(botId)
  if (!entry) {
    entry = {
      liveWrites: new Map(),
      tombstones: new Map(),
      entryFence: 0,
    }
    ledger.bots.set(botId, entry)
  }
  return entry
}

function trimOldestEntries(map: Map<string, number>, maxEntries = MAX_ENTRIES_PER_BOT): void {
  if (map.size <= maxEntries) return
  const overflow = map.size - maxEntries
  let removed = 0
  for (const key of map.keys()) {
    map.delete(key)
    removed += 1
    if (removed >= overflow) break
  }
}

function messageKeys(msg: Pick<ReconcilableMessage, 'id' | 'metadata'>): string[] {
  const keys: string[] = []
  if (msg.id) keys.push(msg.id)
  const persisted = msg.metadata?.persisted_message_id
  if (typeof persisted === 'string' && persisted && persisted !== msg.id) {
    keys.push(persisted)
  }
  return keys
}

function latestTimestamp(map: Map<string, number>, keys: string[]): number {
  let latest = 0
  for (const key of keys) {
    const val = map.get(key)
    if (val !== undefined && val > latest) latest = val
  }
  return latest
}

export function recordLiveWrite(
  ledger: ThreadLedgerState,
  botId: string,
  messageIds: string | string[],
  tick?: number,
): number {
  if (!botId) return ledger.clock
  const stamp = tick ?? nextLedgerTick(ledger)
  const botLedger = getOrCreateBotLedger(ledger, botId)
  const ids = Array.isArray(messageIds) ? messageIds : [messageIds]
  for (const rawId of ids) {
    const id = String(rawId || '').trim()
    if (!id) continue
    botLedger.liveWrites.delete(id)
    botLedger.liveWrites.set(id, stamp)
  }
  trimOldestEntries(botLedger.liveWrites)
  return stamp
}

export function recordTombstone(
  ledger: ThreadLedgerState,
  botId: string,
  messageIds: string | string[],
  tick?: number,
): number {
  if (!botId) return ledger.clock
  const stamp = tick ?? nextLedgerTick(ledger)
  const botLedger = getOrCreateBotLedger(ledger, botId)
  const ids = Array.isArray(messageIds) ? messageIds : [messageIds]
  for (const rawId of ids) {
    const id = String(rawId || '').trim()
    if (!id) continue
    botLedger.tombstones.delete(id)
    botLedger.tombstones.set(id, stamp)
  }
  trimOldestEntries(botLedger.tombstones)
  return stamp
}

export function bumpEntryFence(
  ledger: ThreadLedgerState,
  botId: string,
  tick?: number,
): number {
  if (!botId) return ledger.clock
  const stamp = tick ?? nextLedgerTick(ledger)
  const botLedger = getOrCreateBotLedger(ledger, botId)
  botLedger.entryFence = Math.max(botLedger.entryFence, stamp)
  return botLedger.entryFence
}

export function isSnapshotStale(
  ledger: ThreadLedgerState,
  botId: string,
  requestedAt: number,
): boolean {
  if (!botId) return false
  const botLedger = ledger.bots.get(botId)
  if (!botLedger) return false
  return requestedAt < botLedger.entryFence
}

function shouldKeepLocalMessage(
  localMsg: ReconcilableMessage,
  incomingMsg: ReconcilableMessage,
): boolean {
  if (localMsg.isStreaming && !incomingMsg.isStreaming) return true
  const localLen = (localMsg.content || '').length
  const incomingLen = (incomingMsg.content || '').length
  if (localLen > incomingLen) return true
  if (localMsg.pendingApproval?.decision && !incomingMsg.pendingApproval?.decision) return true
  return false
}

export function reconcileSnapshotMessages<T extends ReconcilableMessage>(
  ledger: ThreadLedgerState,
  botId: string,
  currentMessages: T[],
  incomingSnapshot: T[],
  requestedAt: number,
): T[] {
  if (isSnapshotStale(ledger, botId, requestedAt)) {
    return currentMessages
  }
  const botLedger = ledger.bots.get(botId)
  if (!botLedger) {
    return incomingSnapshot
  }

  // Index local messages by both client id and persisted_message_id.
  const localByKey = new Map<string, T>()
  for (const msg of currentMessages) {
    for (const key of messageKeys(msg)) {
      localByKey.set(key, msg)
    }
  }

  const matchedLocalIds = new Set<string>()
  const merged: T[] = []

  for (const incoming of incomingSnapshot) {
    const inKeys = messageKeys(incoming)
    const tombstonedAt = latestTimestamp(botLedger.tombstones, inKeys)
    if (tombstonedAt >= requestedAt) {
      continue
    }

    let localMatch: T | undefined
    for (const key of inKeys) {
      const hit = localByKey.get(key)
      if (hit) {
        localMatch = hit
        break
      }
    }

    if (localMatch) {
      matchedLocalIds.add(localMatch.id)
      const localKeys = messageKeys(localMatch)
      const localWriteAt = latestTimestamp(botLedger.liveWrites, localKeys)
      if (localWriteAt > requestedAt && shouldKeepLocalMessage(localMatch, incoming)) {
        merged.push(localMatch)
        continue
      }
    }

    merged.push(incoming)
  }

  // Preserve locally written messages that arrived after this snapshot started.
  for (const localMsg of currentMessages) {
    if (matchedLocalIds.has(localMsg.id)) continue
    const localKeys = messageKeys(localMsg)
    const tombstonedAt = latestTimestamp(botLedger.tombstones, localKeys)
    if (tombstonedAt >= requestedAt) continue
    const localWriteAt = latestTimestamp(botLedger.liveWrites, localKeys)
    if (localWriteAt > requestedAt) {
      merged.push(localMsg)
    }
  }

  return merged
}
