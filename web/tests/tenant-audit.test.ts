import assert from 'node:assert/strict'
import test from 'node:test'
import {
  buildAuditQueryString,
  formatAuditActionCategory,
  formatAuditOutcomeBadge,
  formatAuditTimestamp,
  summarizeAuditMetadata,
} from '../src/lib/tenant-audit.ts'

test('buildAuditQueryString encodes filters and switches cleanly to export mode', () => {
  const listQs = buildAuditQueryString({
    days: 7,
    search: ' pg-ops ',
    outcome: 'SUCCESS',
    resource_type: 'api_key',
    limit: 20,
    offset: 40,
  })
  const parsedList = new URLSearchParams(listQs)
  assert.equal(parsedList.get('days'), '7')
  assert.equal(parsedList.get('search'), 'pg-ops')
  assert.equal(parsedList.get('outcome'), 'SUCCESS')
  assert.equal(parsedList.get('resource_type'), 'api_key')
  assert.equal(parsedList.get('limit'), '20')
  assert.equal(parsedList.get('offset'), '40')

  const exportQs = buildAuditQueryString(
    { days: null, search: 'quota', offset: 40 },
    { format: 'csv', limit: 2000 },
  )
  const parsedExport = new URLSearchParams(exportQs)
  assert.equal(parsedExport.get('format'), 'csv')
  assert.equal(parsedExport.get('limit'), '2000')
  assert.equal(parsedExport.get('days'), null)
  assert.equal(parsedExport.get('offset'), null)
  assert.equal(parsedExport.get('search'), 'quota')
})

test('formatAuditActionCategory and formatAuditOutcomeBadge map known prefixes and statuses', () => {
  assert.deepEqual(formatAuditActionCategory('auth.api_key.create'), { label: '权限治理', tone: 'blue' })
  assert.deepEqual(formatAuditActionCategory('mcp.endpoint.publish'), { label: 'MCP / 扩展', tone: 'violet' })
  assert.deepEqual(formatAuditActionCategory('sandbox.terminal.ticket'), { label: '沙箱终端', tone: 'amber' })
  assert.deepEqual(formatAuditActionCategory('agent.read_only_lock.update'), { label: '智能体', tone: 'emerald' })
  assert.deepEqual(formatAuditActionCategory('protocol.service.save'), { label: '接口协议', tone: 'blue' })
  assert.deepEqual(formatAuditActionCategory('custom.other'), { label: '平台配置', tone: 'slate' })

  assert.deepEqual(formatAuditOutcomeBadge('success'), { label: 'SUCCESS', tone: 'emerald' })
  assert.deepEqual(formatAuditOutcomeBadge('DENIED'), { label: 'DENIED', tone: 'amber' })
  assert.deepEqual(formatAuditOutcomeBadge('failed'), { label: 'FAILED', tone: 'rose' })
  assert.deepEqual(formatAuditOutcomeBadge(''), { label: 'UNKNOWN', tone: 'slate' })
})

test('formatAuditTimestamp and summarizeAuditMetadata produce compact display strings', () => {
  assert.equal(formatAuditTimestamp(0), '—')
  assert.match(formatAuditTimestamp(1_700_000_000), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/)

  assert.equal(summarizeAuditMetadata({}), '—')
  assert.equal(summarizeAuditMetadata(null), '—')
  assert.equal(
    summarizeAuditMetadata({
      slug: 'pg-ops',
      scopes: ['a', 'b'],
      enabled: true,
      extra: 'ignored',
    }),
    'slug=pg-ops · scopes=[2] · enabled=true · +1',
  )
  assert.equal(
    summarizeAuditMetadata({ long: 'x'.repeat(40) }),
    `long=${'x'.repeat(28)}…`,
  )
})
