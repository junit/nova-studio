import assert from 'node:assert/strict'
import test from 'node:test'
import {
  DEFAULT_SESSION_KB_OVERRIDE,
  buildChatKnowledgePayload,
  clearAllSessionKnowledge,
  hasSessionKnowledgeOverride,
  resolveEffectiveSharedKbs,
  toggleSessionSharedKb,
  type SessionSharedKbItem,
} from '../src/lib/session-knowledge.ts'

const KBS: SessionSharedKbItem[] = [
  { kb_id: 'kb_ops', name: '运维手册', description: '默认挂载', docs_count: 5, linked: true },
  { kb_id: 'kb_fin', name: '财务制度', description: '未挂载', docs_count: 3, linked: false },
  { kb_id: 'kb_hr', name: '人事规范', description: '未挂载', docs_count: 2, linked: false },
]

test('resolveEffectiveSharedKbs returns linked KBs by default and omits payload override', () => {
  const active = resolveEffectiveSharedKbs(KBS, DEFAULT_SESSION_KB_OVERRIDE)
  assert.deepEqual(
    active.map((k) => [k.kb_id, k.linked]),
    [['kb_ops', true]],
  )
  assert.equal(hasSessionKnowledgeOverride(KBS, DEFAULT_SESSION_KB_OVERRIDE, 2), false)
  assert.deepEqual(buildChatKnowledgePayload(KBS, DEFAULT_SESSION_KB_OVERRIDE), {})
})

test('toggleSessionSharedKb adds unlinked KB as temporary and builds exact payload', () => {
  const next = toggleSessionSharedKb(KBS, DEFAULT_SESSION_KB_OVERRIDE, 'kb_fin')
  const active = resolveEffectiveSharedKbs(KBS, next)
  assert.deepEqual(
    active.map((k) => [k.kb_id, k.linked]),
    [
      ['kb_ops', true],
      ['kb_fin', false],
    ],
  )
  assert.equal(hasSessionKnowledgeOverride(KBS, next, 0), true)
  assert.deepEqual(buildChatKnowledgePayload(KBS, next), {
    selected_shared_kb_ids: ['kb_ops', 'kb_fin'],
  })

  // Toggling it back restores default and clears payload override.
  const reverted = toggleSessionSharedKb(KBS, next, 'kb_fin')
  assert.equal(hasSessionKnowledgeOverride(KBS, reverted, 0), false)
  assert.deepEqual(buildChatKnowledgePayload(KBS, reverted), {})
})

test('toggleSessionSharedKb can temporarily remove a linked default KB', () => {
  const next = toggleSessionSharedKb(KBS, DEFAULT_SESSION_KB_OVERRIDE, 'kb_ops')
  assert.deepEqual(resolveEffectiveSharedKbs(KBS, next), [])
  assert.equal(hasSessionKnowledgeOverride(KBS, next, 0), true)
  assert.deepEqual(buildChatKnowledgePayload(KBS, next), {
    selected_shared_kb_ids: [],
  })
})

test('clearAllSessionKnowledge disables both shared KBs and private KB', () => {
  const cleared = clearAllSessionKnowledge(KBS)
  assert.deepEqual(resolveEffectiveSharedKbs(KBS, cleared), [])
  assert.equal(hasSessionKnowledgeOverride(KBS, cleared, 1), true)
  assert.deepEqual(buildChatKnowledgePayload(KBS, cleared), {
    selected_shared_kb_ids: [],
    include_private_kb: false,
  })
})
