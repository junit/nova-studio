import assert from 'node:assert/strict'
import test from 'node:test'

import {
  categoryLabel,
  highlightSnippetParts,
  severityPresentation,
  verdictPresentation,
} from '../src/lib/skill-security-ui.ts'

test('verdictPresentation maps safe, caution, and dangerous to semantic tokens', () => {
  assert.equal(verdictPresentation('safe').tone, 'emerald')
  assert.equal(verdictPresentation('caution').tone, 'amber')
  assert.equal(verdictPresentation('dangerous').tone, 'red')
  assert.equal(verdictPresentation('unknown').tone, 'slate')
})

test('categoryLabel and severityPresentation localize scanner codes', () => {
  assert.equal(categoryLabel('credentials'), '凭据泄露')
  assert.equal(categoryLabel('escape'), '沙箱逃逸')
  assert.equal(categoryLabel('destructive'), '高危云操作')
  assert.equal(severityPresentation('critical').label, '严重')
  assert.equal(severityPresentation('medium').label, '中危')
})

test('highlightSnippetParts splits matched terms safely without HTML markup', () => {
  const parts = highlightSnippetParts(
    '排查群组 @TGS#2XYZ 报错 502 <script>alert(1)</script>',
    '@TGS#2XYZ 502',
  )
  const highlightedTexts = parts.filter((p) => p.highlighted).map((p) => p.text)
  assert.deepEqual(highlightedTexts, ['@TGS#2XYZ', '502'])
  assert.equal(parts.map((p) => p.text).join(''), '排查群组 @TGS#2XYZ 报错 502 <script>alert(1)</script>')
})
