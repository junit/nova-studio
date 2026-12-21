import test from 'node:test'
import assert from 'node:assert/strict'
import { bulkTextToKvRows, kvRowsToBulkText } from '../src/lib/bulk-kv.ts'
import { extractJsonLeafEntries, queryJsonResponse } from '../src/lib/response-filter.ts'
import {
  buildVariableMap,
  interpolateDeep,
  interpolateRequestDraft,
  interpolateString,
} from '../src/lib/workbench-variables.ts'
import { applyParsedCurlToDraft, parseCurlCommand } from '../src/lib/curl-parser.ts'
import { generateCodeSnippet, parseCurlToCodegenInput } from '../src/lib/codegen.ts'
import { createInitialOpenApiDraft, classifyInvokeResponse } from '../src/lib/workbench-protocol.ts'
import { createAssertionRule, describeAssertionRule, evaluateAssertions } from '../src/lib/workbench-assertions.ts'

test('bulk-kv round-trips enabled/disabled rows and preserves metadata', () => {
  const existing = [
    { id: 'q1', enabled: true, key: 'status', value: 'open', required: true, description: '状态', declared: true },
    { id: 'q2', enabled: false, key: 'limit', value: '20', description: '页大小', declared: true },
  ]
  const text = kvRowsToBulkText(existing)
  assert.equal(text, 'status: open\n// limit: 20')

  const parsed = bulkTextToKvRows('status: closed\n// limit=50\nextra: yes', existing, 'q')
  assert.equal(parsed.length, 3)
  assert.equal(parsed[0].value, 'closed')
  assert.equal(parsed[0].required, true)
  assert.equal(parsed[0].description, '状态')
  assert.equal(parsed[1].enabled, false)
  assert.equal(parsed[1].value, '50')
  assert.equal(parsed[1].description, '页大小')
  assert.equal(parsed[2].key, 'extra')
  assert.equal(parsed[2].value, 'yes')
})

test('response-filter supports JSONPath wildcards, keyword search, and leaf extraction', () => {
  const data = {
    code: 0,
    data: {
      items: [
        { id: 'ord_1', status: 'paid', amount: 100 },
        { id: 'ord_2', status: 'pending', amount: 250 },
      ],
    },
    Response: { Error: { Code: 'InvalidParameter' } },
  }

  assert.deepEqual(queryJsonResponse(data, '$.data.items[*].id').result, ['ord_1', 'ord_2'])
  assert.equal(queryJsonResponse(data, '.Response.Error.Code').result, 'InvalidParameter')
  assert.equal(queryJsonResponse(data, '$.data.items[1].amount').result, 250)

  const kw = queryJsonResponse(data, 'pending')
  assert.deepEqual(kw.result, { data: { items: [{ id: 'ord_2', status: 'pending', amount: 250 }] } })

  const leaves = extractJsonLeafEntries(data)
  assert.ok(leaves.some((l) => l.path === '$.data.items[0].id' && l.value === 'ord_1'))
  assert.ok(leaves.some((l) => l.path === '$.Response.Error.Code' && l.value === 'InvalidParameter'))
})

test('workbench-variables merges global/env scope and interpolates draft deeply', () => {
  const varMap = buildVariableMap(
    [
      { var_id: '1', scope_type: 'global', service_id: '', env_id: '', key: 'uid', value: 'global_u', enabled: true },
      { var_id: '2', scope_type: 'env', service_id: 'im', env_id: 'dev', key: 'uid', value: 'dev_u', enabled: true },
      { var_id: '3', scope_type: 'env', service_id: 'im', env_id: 'dev', key: 'disabled_v', value: 'nope', enabled: false },
    ],
    'im',
    'dev'
  )
  assert.equal(varMap.uid, 'dev_u')
  assert.equal('disabled_v' in varMap, false)

  // Global-only context (e.g. Quick HTTP with empty serviceId) must never leak env-scoped vars
  const globalOnly = buildVariableMap(
    [
      { var_id: '1', scope_type: 'global', service_id: '', env_id: '', key: 'shared_k', value: 'g_val', enabled: true },
      { var_id: '2', scope_type: 'env', service_id: 'im', env_id: 'dev', key: 'im_secret_uid', value: 'dev_u', enabled: true },
    ],
    '',
    ''
  )
  assert.deepEqual(globalOnly, { shared_k: 'g_val' })

  const strRes = interpolateString('user={{uid}}&miss={{missing_one}}', varMap)
  assert.equal(strRes.output, 'user=dev_u&miss={{missing_one}}')
  assert.deepEqual(strRes.usedKeys, ['uid'])
  assert.deepEqual(strRes.missingKeys, ['missing_one'])

  const deepRes = interpolateDeep({ to: '{{uid}}', list: ['{{uid}}'] }, varMap)
  assert.deepEqual(deepRes.output, { to: 'dev_u', list: ['dev_u'] })

  const api: any = {
    api_id: 'svc_order',
    name: 'Order',
    service_type: 'svc',
    protocol: 'openapi',
    http_method: 'POST',
    path_template: '/users/{userId}/orders',
    command: 'createOrder',
    param_locations: { userId: 'path' },
    fields: [{ name: 'userId', label: 'userId', type: 'string', required: true, default: '', placeholder: '', help_text: '', aliases: [], location: 'path' }],
    sample_payload: { userId: '{{uid}}' },
  }
  const draft = createInitialOpenApiDraft(api)
  draft.bodyMode = 'json'
  draft.bodyJsonText = JSON.stringify({ owner: '{{uid}}' })
  const out = interpolateRequestDraft(draft, varMap)
  assert.equal(out.draft.pathParams.userId, 'dev_u')
  assert.deepEqual(JSON.parse(out.draft.bodyJsonText), { owner: 'dev_u' })
})

test('curl-parser parses multi-line cURL with quotes, query, headers, cookies, auth, and JSON body', () => {
  const cmd = `curl -X POST "https://demo.example.com/v1/orders?dry=1&tag=a" \\
    -H "Content-Type: application/json" \\
    -H "Authorization: Bearer tok_123" \\
    -H "X-Trace-Id: tr_9" \\
    -b "sid=abc; lang=zh" \\
    -d '{"sku":"PRO","qty":2}'`
  const parsed = parseCurlCommand(cmd)
  assert.equal(parsed.method, 'POST')
  assert.deepEqual(parsed.queryParams, [
    { key: 'dry', value: '1' },
    { key: 'tag', value: 'a' },
  ])
  assert.deepEqual(parsed.headers, [{ key: 'X-Trace-Id', value: 'tr_9' }])
  assert.deepEqual(parsed.cookies, [
    { key: 'sid', value: 'abc' },
    { key: 'lang', value: 'zh' },
  ])
  assert.deepEqual(parsed.authOverride, { mode: 'bearer', token: 'tok_123' })
  assert.equal(parsed.bodyMode, 'json')
  assert.deepEqual(parsed.bodyJson, { sku: 'PRO', qty: 2 })

  const baseDraft = createInitialOpenApiDraft({
    api_id: 'x',
    name: 'x',
    service_name: 'x',
    command: 'x',
    category: 'c',
    subcategory: '',
    doc_url: '',
    description: '',
    fields: [],
    sample_payload: {},
  })
  const applied = applyParsedCurlToDraft(parsed, baseDraft)
  assert.equal(applied.bodyMode, 'json')
  assert.equal(applied.headers[0].key, 'X-Trace-Id')
})

test('codegen produces idiomatic snippets for all 5 languages from cURL input', () => {
  const curl = `curl -X POST "https://demo.example.com/v1/items" -H "Content-Type: application/json" -H "Authorization: Bearer <redacted>" -d '{"name":"book"}'`
  const input = parseCurlToCodegenInput(curl)
  assert.equal(input.method, 'POST')

  const py = generateCodeSnippet('python_requests', input, curl)
  assert.match(py, /import requests/)
  assert.match(py, /requests\.request\("POST"/)

  const js = generateCodeSnippet('js_fetch', input, curl)
  assert.match(js, /await fetch\(/)
  assert.match(js, /method: "POST"/)

  const go = generateCodeSnippet('go_http', input, curl)
  assert.match(go, /http\.NewRequest\("POST"/)

  const java = generateCodeSnippet('java_httpclient', input, curl)
  assert.match(java, /HttpClient\.newHttpClient\(\)/)
  assert.match(java, /\.method\("POST"/)

  const rawCurl = generateCodeSnippet('curl', input, curl)
  assert.equal(rawCurl, curl)
})

test('workbench-assertions evaluates all 5 targets, 9 operators, variables, and edge cases', () => {
  const rawResponse = {
    status: 'success',
    dry_run: false,
    protocol_id: 'openapi_http',
    cost_ms: 145,
    headers: { 'Content-Type': 'application/json; charset=utf-8', 'X-Trace-Id': 'tr_abc_123' },
    response: {
      ErrorCode: 0,
      ActionStatus: 'OK',
      data: { id: 'ord_42', amount: 250, status: 'paid' },
    },
    invocation: {
      ok: true,
      http_status: 201,
      cost_ms: 145,
      headers: { 'Content-Type': 'application/json; charset=utf-8', 'X-Trace-Id': 'tr_abc_123' },
      payload: {
        kind: 'json',
        data: {
          ErrorCode: 0,
          ActionStatus: 'OK',
          data: { id: 'ord_42', amount: 250, status: 'paid' },
        },
        content_type: 'application/json',
        size_bytes: 80,
      },
      status: { code: 201, label: '201 OK', category: 'success' },
    },
  }
  const responseInfo = classifyInvokeResponse(rawResponse, 'openapi')
  const varMap = { expected_id: 'ord_42' }

  const rules = [
    { id: '1', enabled: true, target: 'status' as const, property: '', operator: 'equals' as const, expected: '201' },
    { id: '2', enabled: true, target: 'cost_ms' as const, property: '', operator: 'lt' as const, expected: '200' },
    { id: '3', enabled: true, target: 'cost_ms' as const, property: '', operator: 'lte' as const, expected: '145' },
    { id: '4', enabled: true, target: 'json_path' as const, property: '$.data.amount', operator: 'gt' as const, expected: '200' },
    { id: '5', enabled: true, target: 'json_path' as const, property: '$.data.amount', operator: 'gte' as const, expected: '250' },
    { id: '6', enabled: true, target: 'json_path' as const, property: '$.data.id', operator: 'equals' as const, expected: '{{expected_id}}' },
    { id: '7', enabled: true, target: 'json_path' as const, property: '$.data.id', operator: 'exists' as const, expected: '' },
    { id: '8', enabled: true, target: 'header' as const, property: 'x-trace-id', operator: 'matches' as const, expected: '^tr_[a-z]+_\\d+$' },
    { id: '9', enabled: true, target: 'header' as const, property: 'content-type', operator: 'contains' as const, expected: 'application/json' },
    { id: '10', enabled: true, target: 'body_text' as const, property: '', operator: 'not_equals' as const, expected: 'empty' },
    // Disabled rule should be skipped
    { id: '11', enabled: false, target: 'status' as const, property: '', operator: 'equals' as const, expected: '500' },
    // Failing edge cases: invalid regex & non-numeric comparison
    { id: '12', enabled: true, target: 'body_text' as const, property: '', operator: 'matches' as const, expected: '[invalid(' },
    { id: '13', enabled: true, target: 'json_path' as const, property: '$.data.status', operator: 'gt' as const, expected: '10' },
  ]

  const summary = evaluateAssertions(rules, responseInfo, rawResponse, varMap)
  assert.ok(summary)
  assert.equal(summary.total, 12)
  assert.equal(summary.passed, 10)
  assert.equal(summary.failed, 2)
  assert.match(summary.results[10].message, /正则表达式无效/)
  assert.match(summary.results[11].message, /数值比较/)

  // Dry-run and cancelled return null
  const dryInfo = classifyInvokeResponse({ dry_run: true, response: { _dry_run: true } }, 'openapi')
  assert.equal(evaluateAssertions(rules, dryInfo, { dry_run: true }, varMap), null)
  assert.equal(evaluateAssertions(rules, responseInfo, { status: 'cancelled' }, varMap), null)

  // Helpers
  const tpl = createAssertionRule('http_200')
  assert.equal(describeAssertionRule(tpl), 'HTTP 状态码 == 200')

  // Canonical invocation path preserves isTencentApi3Error for api3 Error responses
  const tc3ErrorRes = classifyInvokeResponse(
    {
      protocol_id: 'tc_api3',
      response: { ActionStatus: 'FAIL', Response: { Error: { Code: 'AuthFailure', Message: 'bad key' } } },
      invocation: {
        ok: false,
        protocol_id: 'tc_api3',
        status: { code: 'AuthFailure', label: 'ERR AuthFailure', category: 'business_error' },
        payload: {
          kind: 'json',
          data: { Response: { Error: { Code: 'AuthFailure', Message: 'bad key' } } },
          content_type: 'application/json',
          size_bytes: 50,
        },
        error: { code: 'AuthFailure', message: 'bad key', retryable: false },
        cost_ms: 20,
      },
    },
    'api3'
  )
  assert.equal(tc3ErrorRes.isTencentApi3Error, true)
})
