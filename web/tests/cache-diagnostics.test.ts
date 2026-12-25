import assert from 'node:assert/strict'
import test from 'node:test'

import {
  describeDivergenceSegment,
  formatCacheDiagnostics,
} from '../src/lib/cacheDiagnostics.ts'

test('describeDivergenceSegment translates known wire segments cleanly', () => {
  assert.equal(describeDivergenceSegment('model'), '模型切换')
  assert.equal(describeDivergenceSegment('tools'), '工具列表变动')
  assert.equal(describeDivergenceSegment('system'), '系统提示词变动')
  assert.equal(describeDivergenceSegment('messages[3]'), '历史消息[3]变动')
  assert.equal(describeDivergenceSegment('custom_part'), 'custom_part')
})

test('formatCacheDiagnostics formats cache savings and divergence events', () => {
  const view = formatCacheDiagnostics({
    input_tokens: 10000,
    cached_input_tokens: 8000,
    cache_hit_ratio: 0.8,
    cache_economics: {
      estimated_saved_ratio: 0.72,
      divergence_count: 2,
      divergence_events: [
        { step: 2, diverged_at: 'tools' },
        { step: 4, diverged_at: 'messages[1]' },
      ],
      keep_alive_worthwhile: false,
    },
  })

  assert.equal(view.showCacheBadge, true)
  assert.equal(view.hitPct, 80)
  assert.equal(view.savedPct, 72)
  assert.match(view.cacheTooltip, /8000 \/ 10000/)
  assert.match(view.cacheTooltip, /72%/)
  assert.match(view.cacheTooltip, /不保活/)
  assert.equal(view.divergenceCount, 2)
  assert.match(view.divergenceTooltip, /步骤 2: 工具列表变动 \(tools\)/)
  assert.match(view.divergenceTooltip, /步骤 4: 历史消息\[1\]变动 \(messages\[1\]\)/)
})

test('formatCacheDiagnostics falls back to steps[].prefix_diverged_at and handles empty metrics', () => {
  const fallback = formatCacheDiagnostics({
    steps: [
      { step: 1, prefix_diverged_at: null },
      { step: 3, prefix_diverged_at: 'system' },
    ],
  })
  assert.equal(fallback.showCacheBadge, false)
  assert.equal(fallback.divergenceCount, 1)
  assert.match(fallback.divergenceTooltip, /步骤 3: 系统提示词变动 \(system\)/)

  const empty = formatCacheDiagnostics(undefined)
  assert.equal(empty.showCacheBadge, false)
  assert.equal(empty.divergenceCount, 0)
  assert.equal(empty.divergenceTooltip, '')
})
