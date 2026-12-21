import test from 'node:test'
import assert from 'node:assert/strict'
import { buildDocExampleTabPatch } from '../src/lib/workbench-protocol.ts'
import { parseRateLimitSpec } from '../src/components/panels/docs/types.ts'

test('buildDocExampleTabPatch partitions OpenAPI JSON example into path/query/header/body', () => {
  const api: any = {
    api_id: 'pet_update',
    name: 'Update Pet',
    service_type: 'petstore',
    service_name: 'petstore',
    protocol: 'openapi',
    http_method: 'POST',
    path_template: '/pets/{petId}',
    command: '/pets/{petId}',
    fields: [
      { name: 'petId', location: 'path', type: 'string', required: true },
      { name: 'dryRun', location: 'query', type: 'string', required: false },
      { name: 'X-Trace', location: 'header', type: 'string', required: false },
      { name: 'name', location: 'body', type: 'string', required: true },
    ],
    param_locations: {
      petId: 'path',
      dryRun: 'query',
      'X-Trace': 'header',
      name: 'body',
    },
    sample_payload: {},
  }
  const service: any = { id: 'petstore', name: 'Petstore', protocol: 'openapi' }
  const result = buildDocExampleTabPatch(api, service, {
    title: '更新示例',
    content: JSON.stringify({ petId: '42', dryRun: 'true', 'X-Trace': 'abc', name: 'Milo' }),
  })

  assert.ok(result.nextDraft)
  assert.equal(result.targetTab, 'body')
  assert.equal(result.nextDraft.pathParams.petId, '42')
  const qRow = result.nextDraft.queryParams.find((r) => r.key === 'dryRun')
  assert.equal(qRow?.value, 'true')
  assert.equal(qRow?.enabled, true)
  const hRow = result.nextDraft.headers.find((r) => r.key === 'X-Trace')
  assert.equal(hRow?.value, 'abc')
  assert.equal(hRow?.enabled, true)
  assert.deepEqual(JSON.parse(result.nextDraft.bodyJsonText), { name: 'Milo' })
})

test('buildDocExampleTabPatch falls back to raw mode for non-JSON OpenAPI example', () => {
  const api: any = {
    api_id: 'raw_demo',
    name: 'Raw Demo',
    service_type: 'petstore',
    protocol: 'openapi',
    http_method: 'POST',
    path_template: '/raw',
    command: '/raw',
    fields: [],
    sample_payload: {},
  }
  const service: any = { id: 'petstore', name: 'Petstore', protocol: 'openapi' }
  const result = buildDocExampleTabPatch(api, service, {
    title: 'XML 示例',
    content: '<root><id>1</id></root>',
  })
  assert.ok(result.nextDraft)
  assert.equal(result.nextDraft.bodyMode, 'raw')
  assert.equal(result.nextDraft.bodyRawText, '<root><id>1</id></root>')
  assert.equal(result.targetTab, 'body')
})

test('buildDocExampleTabPatch routes Aliyun ACS3 example into partitioned draft', () => {
  const api: any = {
    api_id: 'ali_ecs_desc',
    name: 'DescribeInstances',
    service_type: 'ecs',
    protocol: 'aliyun_acs3',
    http_method: 'POST',
    path_template: '/',
    command: 'DescribeInstances',
    action: 'DescribeInstances',
    fields: [{ name: 'RegionId', location: 'query', type: 'string', required: true }],
    param_locations: { RegionId: 'query' },
    sample_payload: {},
  }
  const service: any = { id: 'ecs', name: 'ECS', protocol: 'aliyun_acs3' }
  const result = buildDocExampleTabPatch(api, service, {
    title: 'ACS3 示例',
    content: JSON.stringify({ RegionId: 'cn-hangzhou' }),
  })
  assert.ok(result.nextDraft)
  assert.equal(result.targetTab, 'params')
  assert.equal(result.nextDraft.queryParams.find((r) => r.key === 'RegionId')?.value, 'cn-hangzhou')
})

test('buildDocExampleTabPatch extracts IM Text convenience field only for rest protocol', () => {
  const example = {
    title: '单聊文本',
    content: JSON.stringify({
      To_Account: 'u1',
      MsgBody: [{ MsgType: 'TIMTextElem', MsgContent: { Text: 'hello' } }],
    }),
  }

  const imRes = buildDocExampleTabPatch(
    { api_id: 'im_send', service_type: 'im', protocol: 'rest', command: 'sendmsg', fields: [] } as any,
    { id: 'im', protocol: 'rest' } as any,
    example
  )
  assert.equal(imRes.patch.formData.Text, 'hello')

  const api3Res = buildDocExampleTabPatch(
    { api_id: 'live_op', service_type: 'live', protocol: 'api3', command: 'Describe', fields: [] } as any,
    { id: 'live', protocol: 'api3' } as any,
    example
  )
  assert.equal(api3Res.patch.formData.Text, undefined)
})

test('parseRateLimitSpec parses rich multi-dim and simple rate limits', () => {
  assert.equal(parseRateLimitSpec(''), null)
  assert.equal(parseRateLimitSpec(undefined), null)

  const simple = parseRateLimitSpec('默认 20 次/秒。')
  assert.ok(simple)
  assert.equal(simple.coreBadge, '20次/秒')
  assert.equal(simple.recommendedInterval, '≥ 50ms')
  assert.equal(simple.isRichSpec, false)

  const rich = parseRateLimitSpec(
    '默认接口请求频率限制：100 次/秒。日累计：50000 条/天。注意：如需提升配额请联系客服。'
  )
  assert.ok(rich)
  assert.equal(rich.isRichSpec, true)
  assert.equal(rich.notices.length, 1)
  assert.ok(rich.metrics.length >= 1)
})
