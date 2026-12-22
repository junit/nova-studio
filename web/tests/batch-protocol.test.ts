import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  buildAutoFieldMapping,
  extractBaseRequestOptionsFromDraft,
  extractBatchRowLabel,
  formatExtractFieldSpecs,
  parseExtractFieldSpec,
  stripBatchResultMetadata,
} from '../src/lib/batch-protocol.ts'

test('buildAutoFieldMapping aligns exact, alias, and normalized names', () => {
  const mapping = buildAutoFieldMapping(
    ['OrderId', 'user_acct', 'region', 'extra_note'],
    [
      { name: 'order_id', aliases: [] },
      { name: 'to_account', aliases: ['user_acct'] },
      { name: 'Region', aliases: [] },
    ]
  )
  assert.deepEqual(mapping, {
    order_id: 'OrderId',
    to_account: 'user_acct',
    Region: 'region',
  })
})

test('extractBatchRowLabel prefers required path/query fields over fallback keys', () => {
  const label = extractBatchRowLabel(
    { note: 'demo', order_id: 'ORD-99', StreamName: 'stream-a' },
    {
      fields: [
        { name: 'order_id', label: 'Order', type: 'string', required: true, location: 'path' },
      ],
    } as any
  )
  assert.equal(label, 'ORD-99')
})

test('extractBaseRequestOptionsFromDraft strips auth overrides, cookies, and sensitive headers', () => {
  const opts = extractBaseRequestOptionsFromDraft(
    {
      pathParams: { order_id: '{{oid}}' },
      queryParams: [{ id: '1', key: 'env', value: 'staging', enabled: true }],
      headers: [
        { id: 'h1', key: 'Authorization', value: 'Bearer secret', enabled: true },
        { id: 'h2', key: 'X-Api-Key', value: 'k123', enabled: true },
        { id: 'h3', key: 'X-Tenant', value: 'acme', enabled: true },
      ],
      cookies: [{ id: 'c1', key: 'sid', value: 'abc', enabled: true }],
      bodyMode: 'json',
      bodyJsonText: '{"source":"workbench"}',
      bodyRawText: '',
      bodyFormData: [],
      auth: { mode: 'bearer', token: 'top-secret' },
    } as any,
    null
  )
  assert.ok(opts)
  assert.equal('auth_override' in opts, false)
  assert.equal('cookies' in opts, false)
  assert.deepEqual(opts.headers, [{ key: 'X-Tenant', value: 'acme', enabled: true }])
  assert.deepEqual(opts.body_json, { source: 'workbench' })
  assert.deepEqual(opts.path_params, { order_id: '{{oid}}' })
})

test('parseExtractFieldSpec and formatExtractFieldSpecs roundtrip and cap at 10', () => {
  const rules = parseExtractFieldSpec(
    'req_id=$.Response.RequestId, order_id=$.data.id, $.items[0].name'
  )
  assert.deepEqual(rules, [
    { alias: 'req_id', path: '$.Response.RequestId' },
    { alias: 'order_id', path: '$.data.id' },
    { alias: 'name', path: '$.items[0].name' },
  ])
  assert.equal(
    formatExtractFieldSpecs(rules),
    'req_id=$.Response.RequestId, order_id=$.data.id, name=$.items[0].name'
  )
  const many = Array.from({ length: 15 }, (_, i) => `f${i}=$.x.${i}`).join(',')
  assert.equal(parseExtractFieldSpec(many).length, 10)
})

test('stripBatchResultMetadata removes HTTP/protocol/extracted execution keys', () => {
  const clean = stripBatchResultMetadata({
    order_id: 'ORD-1',
    _status: 'FAIL',
    _err_code: -422,
    _err_info: 'bad',
    _cost_ms: 12,
    _http_status: 400,
    _protocol: 'openapi_http',
    _ext_req_id: 'r1',
    status: 'FAIL',
  })
  assert.deepEqual(clean, { order_id: 'ORD-1' })
})

test('extractBaseRequestOptionsFromDraft strips sensitive headers and query params', () => {
  const opts = extractBaseRequestOptionsFromDraft(
    {
      pathParams: {},
      queryParams: [
        { id: 'q1', key: 'api_key', value: 'secret-key', enabled: true },
        { id: 'q2', key: 'region', value: 'cn-hz', enabled: true },
      ],
      headers: [
        { id: 'h1', key: 'X-ACS-Security-Token', value: 'sts', enabled: true },
        { id: 'h2', key: 'X-Signature', value: 'sig', enabled: true },
        { id: 'h3', key: 'X-Env', value: 'prod', enabled: true },
      ],
      cookies: [],
      bodyMode: 'none',
      bodyJsonText: '',
      bodyRawText: '',
      bodyFormData: [],
      auth: { mode: 'inherit' },
    } as any,
    null
  )
  assert.ok(opts)
  assert.deepEqual(opts.query_params, [{ key: 'region', value: 'cn-hz', enabled: true }])
  assert.deepEqual(opts.headers, [{ key: 'X-Env', value: 'prod', enabled: true }])
})

test('extractBaseRequestOptionsFromLegacyPayload supports IM/Live JSON and form modes', async () => {
  const { extractBaseRequestOptionsFromLegacyPayload } = await import(
    '../src/lib/batch-protocol.ts'
  )
  const fromJson = extractBaseRequestOptionsFromLegacyPayload(
    { DomainName: 'ignored.example.com' },
    '{"DomainName":"live.example.com","AppName":"live","token":"drop-me"}',
    'json'
  )
  assert.deepEqual(fromJson, {
    body_json: { DomainName: 'live.example.com', AppName: 'live' },
  })

  const fromForm = extractBaseRequestOptionsFromLegacyPayload(
    { SyncOtherMachine: 2, usersig: 'secret', nested: { api_key: 'x', ok: true } },
    '{}',
    'form'
  )
  assert.deepEqual(fromForm, {
    body_json: { SyncOtherMachine: 2, nested: { ok: true } },
  })
})
