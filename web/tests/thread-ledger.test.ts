import assert from 'node:assert/strict'
import test from 'node:test'

import {
  bumpEntryFence,
  createThreadLedger,
  isSnapshotStale,
  nextLedgerTick,
  reconcileSnapshotMessages,
  recordLiveWrite,
  recordTombstone,
  type ReconcilableMessage,
} from '../src/lib/threadLedger.ts'

test('stale snapshot preserves newly sent and streamed messages', () => {
  const ledger = createThreadLedger()
  const requestedAt = nextLedgerTick(ledger)

  recordLiveWrite(ledger, 'bot1', ['usr-new', 'ast-new'])

  const current: ReconcilableMessage[] = [
    { id: 'm1', role: 'user', content: 'old question' },
    { id: 'usr-new', role: 'user', content: 'new question' },
    { id: 'ast-new', role: 'assistant', content: 'streaming answer...', isStreaming: true },
  ]
  const incoming: ReconcilableMessage[] = [
    { id: 'm1', role: 'user', content: 'old question' },
  ]

  const merged = reconcileSnapshotMessages(ledger, 'bot1', current, incoming, requestedAt)
  assert.deepEqual(
    merged.map((m) => m.id),
    ['m1', 'usr-new', 'ast-new'],
  )
})

test('same-id live message is not regressed by older shorter snapshot', () => {
  const ledger = createThreadLedger()
  const requestedAt = nextLedgerTick(ledger)

  recordLiveWrite(ledger, 'bot1', ['ast-1', 'srv-1'])

  const current: ReconcilableMessage[] = [
    {
      id: 'ast-1',
      role: 'assistant',
      content: 'complete live streamed response text',
      isStreaming: true,
      metadata: { persisted_message_id: 'srv-1' },
    },
  ]
  const incoming: ReconcilableMessage[] = [
    {
      id: 'srv-1',
      role: 'assistant',
      content: 'partial',
      isStreaming: false,
    },
  ]

  const merged = reconcileSnapshotMessages(ledger, 'bot1', current, incoming, requestedAt)
  assert.equal(merged.length, 1)
  assert.equal(merged[0].content, 'complete live streamed response text')
  assert.equal(merged[0].isStreaming, true)
})

test('tombstoned message is not resurrected by stale snapshot', () => {
  const ledger = createThreadLedger()
  const requestedAt = nextLedgerTick(ledger)

  recordTombstone(ledger, 'bot1', 'm-deleted')

  const incoming: ReconcilableMessage[] = [
    { id: 'm-keep', role: 'user', content: 'keep' },
    { id: 'm-deleted', role: 'assistant', content: 'should stay gone' },
  ]
  const merged = reconcileSnapshotMessages(ledger, 'bot1', [], incoming, requestedAt)
  assert.deepEqual(merged.map((m) => m.id), ['m-keep'])
})

test('entryFence drops in-flight snapshot taken before clear/switch', () => {
  const ledger = createThreadLedger()
  const beforeClear = nextLedgerTick(ledger)
  bumpEntryFence(ledger, 'bot1')
  assert.equal(isSnapshotStale(ledger, 'bot1', beforeClear), true)

  const staleIncoming: ReconcilableMessage[] = [
    { id: 'm-old', role: 'user', content: 'should not come back' },
  ]
  const merged = reconcileSnapshotMessages(ledger, 'bot1', [], staleIncoming, beforeClear)
  assert.deepEqual(merged, [])

  // Snapshot started AFTER fence bump is accepted normally.
  const afterClear = nextLedgerTick(ledger)
  assert.equal(isSnapshotStale(ledger, 'bot1', afterClear), false)
  const freshMerged = reconcileSnapshotMessages(ledger, 'bot1', [], staleIncoming, afterClear)
  assert.deepEqual(freshMerged, staleIncoming)
})

test('newer snapshot cleanly replaces non-streaming local message', () => {
  const ledger = createThreadLedger()
  recordLiveWrite(ledger, 'bot1', 'm1')
  const requestedAt = nextLedgerTick(ledger)

  const current: ReconcilableMessage[] = [{ id: 'm1', role: 'assistant', content: 'draft' }]
  const incoming: ReconcilableMessage[] = [{ id: 'm1', role: 'assistant', content: 'final persisted text' }]
  const merged = reconcileSnapshotMessages(ledger, 'bot1', current, incoming, requestedAt)
  assert.equal(merged[0].content, 'final persisted text')
})
