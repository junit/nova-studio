import assert from 'node:assert/strict'
import test from 'node:test'
import {
  validateDynamicHeaderRows,
  validateEndpointSlug,
  validatePublishedEndpointDraft,
} from '../src/lib/mcp-endpoints.ts'

test('validateEndpointSlug enforces safe lowercase slugs and blocks reserved words', () => {
  assert.deepEqual(validateEndpointSlug('Ops-Team_1'), { ok: true, slug: 'ops-team_1' })
  assert.equal(validateEndpointSlug('a').ok, false)
  assert.equal(validateEndpointSlug('-bad').ok, false)
  assert.equal(validateEndpointSlug('policy').ok, false)
  assert.equal(validateEndpointSlug('endpoints').ok, false)
  assert.equal(validateEndpointSlug('admin').ok, false)
  assert.equal(validateEndpointSlug('foo/bar').ok, false)
})

test('validatePublishedEndpointDraft parses lists and builds policy payload', () => {
  const res = validatePublishedEndpointDraft({
    slug: 'data-ops',
    name: '数据团队只读',
    description: '限定查询',
    enabled: true,
    mode: 'readonly',
    allowedServices: 'IM, live, im',
    allowApis: 'im:get_*\n live:list_*',
    denyApis: '*:delete_*',
    requireApiKey: true,
    allowedApiKeyIds: 'ak_1, ak_2, ak_1',
    allowedSubjects: 'alice; bob',
  })
  assert.equal(res.ok, true)
  if (res.ok) {
    assert.deepEqual(res.payload.policy.allowed_services, ['im', 'live'])
    assert.deepEqual(res.payload.policy.allow_apis, ['im:get_*', 'live:list_*'])
    assert.deepEqual(res.payload.allowed_api_key_ids, ['ak_1', 'ak_2'])
    assert.deepEqual(res.payload.allowed_subjects, ['alice', 'bob'])
  }
})

test('validateDynamicHeaderRows enforces allowlisted variables and forbids auth/conflicts', () => {
  const ok = validateDynamicHeaderRows(
    [
      { key: 'X-Nova-User', value: '{{principal.subject}}' },
      { key: 'X-Nova-Tenant', value: 'tenant:{{principal.tenant_id}}' },
      { key: 'X-Nova-Mode', value: '{{context.run_mode}}' },
    ],
    ['X-API-Key'],
  )
  assert.equal(ok.ok, true)
  if (ok.ok) {
    assert.equal(ok.headers['X-Nova-User'], '{{principal.subject}}')
  }

  assert.equal(
    validateDynamicHeaderRows([{ key: 'Authorization', value: 'Bearer {{principal.subject}}' }]).ok,
    false,
  )
  assert.equal(
    validateDynamicHeaderRows([{ key: 'X-Leak', value: '{{env.SECRET}}' }]).ok,
    false,
  )
  assert.equal(
    validateDynamicHeaderRows([{ key: 'X-API-Key', value: '{{principal.subject}}' }], ['x-api-key']).ok,
    false,
  )
  assert.equal(
    validateDynamicHeaderRows([{ key: 'X-Dup', value: 'a' }, { key: 'x-dup', value: 'b' }]).ok,
    false,
  )
})
