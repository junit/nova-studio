import assert from 'node:assert/strict'
import test from 'node:test'
import {
  applyBatchCopilotDraft,
  applySingleCopilotDraftToLegacy,
  applySingleCopilotDraftToPartitioned,
  mergeCopilotAssertions,
  sanitizeDraftForCopilot,
} from '../src/lib/workbench-copilot.ts'
import type { OpenApiRequestDraft } from '../src/lib/workbench-protocol.ts'

test('sanitizeDraftForCopilot strips sensitive headers while keeping benign context', () => {
  const draft: OpenApiRequestDraft = {
    pathParams: { userId: 'u1' },
    queryParams: [{ id: 'q1', enabled: true, key: 'dry', value: '1' }],
    headers: [
      { id: 'h1', enabled: true, key: 'Authorization', value: 'Bearer secret' },
      { id: 'h2', enabled: true, key: 'X-Trace-Id', value: 'tr-1' },
    ],
    cookies: [],
    bodyMode: 'json',
    bodyJsonText: '{"name":"nova"}',
    bodyJsonError: null,
    bodyRawText: '',
    bodyRawContentType: 'text/plain',
    bodyFormData: [],
    bodyUrlEncoded: [],
    authOverride: { enabled: false, scheme: 'none' },
  }
  const clean = sanitizeDraftForCopilot(draft, {}, '{}', 'json')
  assert.deepEqual(clean.body_json, { name: 'nova' })
  assert.deepEqual(clean.path_params, { userId: 'u1' })
  assert.deepEqual(clean.headers, [{ key: 'X-Trace-Id', value: 'tr-1' }])
})

test('applySingleCopilotDraft merges partitioned/legacy drafts and deduplicates assertions', () => {
  const base: OpenApiRequestDraft = {
    pathParams: { id: 'old' },
    queryParams: [{ id: 'q1', enabled: true, key: 'page', value: '1' }],
    headers: [],
    cookies: [],
    bodyMode: 'none',
    bodyJsonText: '',
    bodyJsonError: null,
    bodyRawText: '',
    bodyRawContentType: 'text/plain',
    bodyFormData: [],
    bodyUrlEncoded: [],
    authOverride: { enabled: false, scheme: 'none' },
  }
  const next = applySingleCopilotDraftToPartitioned(base, {
    summary: 'ok',
    diagnosis: '',
    body_json: { name: 'demo', count: 2 },
    path_params: { id: 'new_id' },
    query_params: [
      { key: 'page', value: '2' },
      { key: 'lang', value: 'zh' },
    ],
    headers: [
      { key: 'Authorization', value: 'Bearer forbidden' },
      { key: 'X-Demo', value: 'yes' },
    ],
    assertions: [],
  })
  assert.equal(next.pathParams.id, 'new_id')
  assert.equal(next.queryParams.find((r) => r.key === 'page')?.value, '2')
  assert.equal(next.queryParams.find((r) => r.key === 'lang')?.value, 'zh')
  assert.deepEqual(
    next.headers.map((h) => h.key),
    ['X-Demo'],
  )
  assert.equal(next.bodyMode, 'json')
  assert.deepEqual(JSON.parse(next.bodyJsonText), { name: 'demo', count: 2 })

  const legacy = applySingleCopilotDraftToLegacy({ keep: 1, name: 'old' }, {
    summary: 'ok',
    diagnosis: '',
    body_json: { name: 'new' },
    path_params: {},
    query_params: [],
    headers: [],
    assertions: [],
  })
  assert.deepEqual(legacy, { keep: 1, name: 'new' })

  const mergedAssertions = mergeCopilotAssertions(
    [{ id: 'a1', enabled: true, target: 'status', property: '', operator: 'equals', expected: '200' }],
    [
      { target: 'status', property: '', operator: 'equals', expected: '200' },
      { target: 'cost_ms', property: '', operator: 'lte', expected: '5000' },
    ],
  )
  assert.equal(mergedAssertions.length, 2)
})

test('applyBatchCopilotDraft drops hallucinated columns and caps extract_fields at 10', () => {
  const result = applyBatchCopilotDraft(
    { fixed: { __const__: 'v1' } },
    [{ alias: 'a0', path: '$.a0' }],
    {
      summary: 'batch',
      field_mapping: {
        user_id: 'uid_col',
        bad_field: 'missing_col',
        env: { __const__: 'prod' },
      },
      extract_fields: Array.from({ length: 12 }, (_, i) => ({
        alias: `a${i}`,
        path: `$.a${i}`,
      })),
      sample_rows: [],
    },
    ['uid_col'],
  )
  assert.deepEqual(result.fieldMapping, {
    fixed: { __const__: 'v1' },
    user_id: 'uid_col',
    env: { __const__: 'prod' },
  })
  assert.deepEqual(result.droppedColumns, ['bad_field->missing_col'])
  assert.equal(result.extractFields.length, 10)
})
