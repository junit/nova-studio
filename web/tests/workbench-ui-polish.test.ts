import test from 'node:test'
import assert from 'node:assert/strict'
import { CODEGEN_LANG_META, tokenizeCodeLine } from '../src/lib/code-highlight.ts'
import { buildEffectiveVariableEntries } from '../src/lib/workbench-variables.ts'
import {
  inferParamFieldKind,
  parseQueryArrayItems,
  serializeQueryArrayItems,
  tryParseJsonParam,
} from '../src/lib/param-value-helpers.ts'

test('CODEGEN_LANG_META covers all 5 languages with filenames', () => {
  assert.equal(CODEGEN_LANG_META.curl.filename, 'request.sh')
  assert.equal(CODEGEN_LANG_META.python_requests.filename, 'request.py')
  assert.equal(CODEGEN_LANG_META.js_fetch.filename, 'request.js')
  assert.equal(CODEGEN_LANG_META.go_http.filename, 'main.go')
  assert.equal(CODEGEN_LANG_META.java_httpclient.filename, 'Request.java')
})

test('tokenizeCodeLine classifies keywords, flags, urls, strings, numbers, and comments', () => {
  const curlTokens = tokenizeCodeLine('curl -X POST "https://api.example.com/v1/pets"', 'curl')
  assert.ok(curlTokens.some((t) => t.kind === 'keyword' && t.text === 'curl'))
  assert.ok(curlTokens.some((t) => t.kind === 'flag' && t.text === '-X'))
  assert.ok(curlTokens.some((t) => t.kind === 'flag' && t.text === 'POST'))
  assert.ok(curlTokens.some((t) => t.kind === 'url' && t.text.includes('https://api.example.com')))

  const pyTokens = tokenizeCodeLine('import requests  # client lib', 'python_requests')
  assert.equal(pyTokens[0].kind, 'keyword')
  assert.equal(pyTokens[0].text, 'import')
  assert.ok(pyTokens.some((t) => t.kind === 'comment' && t.text.includes('# client lib')))

  const jsTokens = tokenizeCodeLine('const status = 200', 'js_fetch')
  assert.ok(jsTokens.some((t) => t.kind === 'keyword' && t.text === 'const'))
  assert.ok(jsTokens.some((t) => t.kind === 'number' && t.text === '200'))

  const goComment = tokenizeCodeLine('  // comment line', 'go_http')
  assert.deepEqual(goComment, [{ kind: 'comment', text: '  // comment line' }])
})

test('buildEffectiveVariableEntries flags env overrides over global variables', () => {
  const entries = buildEffectiveVariableEntries(
    [
      { var_id: 'g1', scope_type: 'global', service_id: '', env_id: '', key: 'shared_id', value: 'global-v', enabled: true },
      { var_id: 'g2', scope_type: 'global', service_id: '', env_id: '', key: 'only_global', value: 'g-only', enabled: true },
      { var_id: 'g3', scope_type: 'global', service_id: '', env_id: '', key: 'disabled_g', value: 'off', enabled: false },
      { var_id: 'e1', scope_type: 'env', service_id: 'im', env_id: 'prod', key: 'shared_id', value: 'env-v', enabled: true },
      { var_id: 'e2', scope_type: 'env', service_id: 'im', env_id: 'prod', key: 'only_env', value: 'e-only', enabled: true },
      { var_id: 'e3', scope_type: 'env', service_id: 'live', env_id: 'prod', key: 'other_svc', value: 'skip', enabled: true },
    ],
    'im',
    'prod'
  )

  assert.deepEqual(
    entries.map((e) => [e.key, e.value, e.source]),
    [
      ['only_env', 'e-only', 'env'],
      ['only_global', 'g-only', 'global'],
      ['shared_id', 'env-v', 'env_override'],
    ]
  )
  assert.equal(entries.find((e) => e.key === 'shared_id')?.overriddenGlobalValue, 'global-v')
})

test('parseQueryArrayItems and serializeQueryArrayItems honor OpenAPI style/explode', () => {
  assert.deepEqual(parseQueryArrayItems('a, b, c'), ['a', 'b', 'c'])
  assert.equal(serializeQueryArrayItems(['a', 'b', 'c']), 'a, b, c')

  assert.deepEqual(parseQueryArrayItems('x y z', 'spaceDelimited', false), ['x', 'y', 'z'])
  assert.equal(serializeQueryArrayItems(['x', 'y', 'z'], 'spaceDelimited', false), 'x y z')

  assert.deepEqual(parseQueryArrayItems('p1|p2|p3', 'pipeDelimited', false), ['p1', 'p2', 'p3'])
  assert.equal(serializeQueryArrayItems(['p1', 'p2', 'p3'], 'pipeDelimited', false), 'p1|p2|p3')

  assert.deepEqual(parseQueryArrayItems('["one","two"]'), ['one', 'two'])
  assert.deepEqual(parseQueryArrayItems(''), [])
})

test('inferParamFieldKind classifies json, array, enum, boolean, number, date, datetime, password', () => {
  assert.equal(inferParamFieldKind({ type: 'json' }), 'json_object')
  assert.equal(inferParamFieldKind({ type: 'object' }), 'json_object')
  assert.equal(
    inferParamFieldKind({ type: 'array' }, { item_schema: { type: 'object', fields: [{ name: 'id', label: 'id', type: 'string', required: true, default: '', placeholder: '', help_text: '', aliases: [] }] } }),
    'json_array'
  )
  assert.equal(inferParamFieldKind({ type: 'array' }, { item_schema: { type: 'string' } }), 'primitive_array')
  assert.equal(inferParamFieldKind({ type: 'string', enumValues: ['a', 'b'] }), 'enum')
  assert.equal(inferParamFieldKind({ type: 'boolean' }), 'boolean')
  assert.equal(inferParamFieldKind({ type: 'integer' }), 'number')
  assert.equal(inferParamFieldKind({ type: 'string', format: 'date' }), 'date')
  assert.equal(inferParamFieldKind({ type: 'string', format: 'date-time' }), 'datetime')
  assert.equal(inferParamFieldKind({ type: 'string', format: 'password' }), 'password')
  assert.equal(inferParamFieldKind({ type: 'string' }), 'string')
})

test('tryParseJsonParam summarizes valid and invalid JSON safely', () => {
  assert.deepEqual(tryParseJsonParam('', 'object'), { valid: true, value: {}, summary: '空对象 { }' })
  assert.deepEqual(tryParseJsonParam('', 'array'), { valid: true, value: [], summary: '空数组 [ ]' })
  assert.equal(tryParseJsonParam('{"a":1,"b":2}', 'object').summary, '{ 2 个字段 }')
  assert.equal(tryParseJsonParam('[1,2,3]', 'array').summary, '[ 3 项 ]')
  assert.equal(tryParseJsonParam('{bad', 'object').valid, false)
})
