import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  buildRewindTimeline,
  findMatchingSnapshotForTurn,
  resolveInitialRewindSelection,
  type RewindMessageLike,
  type RewindSnapshotLike,
} from '../src/lib/rewind-timeline.ts'

test('buildRewindTimeline handles empty list and multi-assistant turns newest-first', () => {
  assert.deepEqual(buildRewindTimeline([]), [])

  const msgs: RewindMessageLike[] = [
    { id: 'u1', role: 'user', content: '第一问', timestamp: '2026-12-28T10:00:00.000Z', attachments: [{ id: 'a1', name: 'doc.md' }] },
    { id: 'a1', role: 'assistant', content: '   第一答   ' + 'x'.repeat(140) },
    { id: 'a1b', role: 'assistant', content: '补充回答' },
    { id: 's1', role: 'system', content: '新话题' },
    { id: 'u2', role: 'user', content: '第二问', timestamp: '2026-12-28T10:05:00.000Z', metadata: { persisted_message_id: 'db-u2' } },
    { id: 'a2', role: 'assistant', content: '第二答' },
  ]
  const timeline = buildRewindTimeline(msgs)
  assert.equal(timeline.length, 2)

  // Newest turn first
  assert.equal(timeline[0].turnIndex, 2)
  assert.equal(timeline[0].turnsFromEnd, 1)
  assert.equal(timeline[0].persistedMessageId, 'db-u2')
  assert.equal(timeline[0].removedCount, 2)
  assert.equal(timeline[0].removedTurnCount, 1)
  assert.equal(timeline[0].turnMessageCount, 2)
  assert.equal(timeline[0].replyPreview, '第二答')

  // Earlier turn includes subsequent system/assistant/user messages in removedCount,
  // while turnMessageCount only counts paired assistant messages (matching backend delete_conversation_turn).
  assert.equal(timeline[1].turnIndex, 1)
  assert.equal(timeline[1].turnsFromEnd, 2)
  assert.equal(timeline[1].attachmentCount, 1)
  assert.equal(timeline[1].removedCount, 6)
  assert.equal(timeline[1].removedTurnCount, 2)
  assert.equal(timeline[1].turnMessageCount, 3)
  assert.ok(timeline[1].replyPreview.endsWith('…'))
  assert.ok(timeline[1].replyPreview.startsWith('第一答 '))
})

test('findMatchingSnapshotForTurn picks newest snapshot at or before cutoff + 1s regardless of order', () => {
  const turnTs = '2026-12-28T10:05:00.000Z'
  const cutoff = Date.parse(turnTs) / 1000
  const snaps: RewindSnapshotLike[] = [
    { snapshot_id: 'snap-after', label: 'after', created_at: cutoff + 2.0 },
    { snapshot_id: 'snap-old', label: 'old', created_at: cutoff - 10.0 },
    { snapshot_id: 'snap-best', label: 'best', created_at: cutoff + 0.5 },
  ]

  assert.equal(findMatchingSnapshotForTurn(turnTs, snaps)?.snapshot_id, 'snap-best')
  assert.equal(findMatchingSnapshotForTurn(undefined, snaps), null)
  assert.equal(findMatchingSnapshotForTurn('invalid-date', snaps), null)
  assert.equal(findMatchingSnapshotForTurn(turnTs, []), null)
  assert.equal(findMatchingSnapshotForTurn(turnTs, [{ snapshot_id: 'too-new', created_at: cutoff + 5.0 }]), null)
})

test('resolveInitialRewindSelection matches persistedMessageId, ui messageId, and clamps turnsBack', () => {
  assert.equal(resolveInitialRewindSelection([]), null)

  const timeline = buildRewindTimeline([
    { id: 'u1', role: 'user', content: 'Q1', metadata: { persisted_message_id: 'db-u1' } },
    { id: 'a1', role: 'assistant', content: 'A1' },
    { id: 'u2', role: 'user', content: 'Q2', metadata: { persisted_message_id: 'db-u2' } },
    { id: 'a2', role: 'assistant', content: 'A2' },
    { id: 'u3', role: 'user', content: 'Q3', metadata: { persisted_message_id: 'db-u3' } },
  ])

  assert.equal(resolveInitialRewindSelection(timeline, { messageId: 'db-u1' })?.messageId, 'u1')
  assert.equal(resolveInitialRewindSelection(timeline, { messageId: 'u2' })?.messageId, 'u2')
  assert.equal(resolveInitialRewindSelection(timeline, { turnsBack: 1 })?.messageId, 'u3')
  assert.equal(resolveInitialRewindSelection(timeline, { turnsBack: 2 })?.messageId, 'u2')
  assert.equal(resolveInitialRewindSelection(timeline, { turnsBack: 99 })?.messageId, 'u1')
  assert.equal(resolveInitialRewindSelection(timeline, { turnsBack: 0 })?.messageId, 'u3')
  assert.equal(resolveInitialRewindSelection(timeline, { messageId: 'missing', turnsBack: 2 })?.messageId, 'u2')
})
