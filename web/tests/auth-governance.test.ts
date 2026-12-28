import assert from 'node:assert/strict'
import { describe, it } from 'node:test'

import {
  API_KEY_SCOPE_PRESETS,
  formatTimestampShort,
  validateCreateApiKeyDraft,
  validateRateLimitDraft,
} from '../src/lib/auth-governance.ts'

describe('auth-governance helpers', () => {
  it('exposes canonical scope presets', () => {
    const ids = API_KEY_SCOPE_PRESETS.map((p) => p.id)
    assert.deepEqual(ids, ['readonly', 'chat_agent', 'mcp_client'])
    assert.ok(API_KEY_SCOPE_PRESETS[0].scopes.includes('bots:read'))
    assert.ok(API_KEY_SCOPE_PRESETS[1].scopes.includes('chat'))
    assert.deepEqual(API_KEY_SCOPE_PRESETS[2].scopes, ['mcp:use'])
  })

  it('validates create API key drafts strictly', () => {
    assert.equal(validateCreateApiKeyDraft({ name: '  ', scopes: ['bots:read'] }).ok, false)
    assert.equal(validateCreateApiKeyDraft({ name: 'ok', scopes: [] }).ok, false)
    assert.equal(
      validateCreateApiKeyDraft({ name: 'bad-exp', scopes: ['bots:read'], expiresInDays: '0' }).ok,
      false,
    )
    assert.equal(
      validateCreateApiKeyDraft({ name: 'bad-exp2', scopes: ['bots:read'], expiresInDays: '9999' }).ok,
      false,
    )
    assert.equal(
      validateCreateApiKeyDraft({ name: 'bad-rpm', scopes: ['bots:read'], rateLimitRpm: '-1' }).ok,
      false,
    )
    assert.equal(
      validateCreateApiKeyDraft({ name: 'bad-rpm2', scopes: ['bots:read'], rateLimitRpm: '60001' }).ok,
      false,
    )

    const valid = validateCreateApiKeyDraft({
      name: '  ci-key  ',
      scopes: ['bots:read', 'bots:read', 'chat'],
      expiresInDays: '30',
      rateLimitRpm: '120',
    })
    assert.equal(valid.ok, true)
    if (valid.ok) {
      assert.deepEqual(valid.payload, {
        name: 'ci-key',
        scopes: ['bots:read', 'chat'],
        expires_in_days: 30,
        rate_limit_rpm: 120,
      })
    }

    const noLimits = validateCreateApiKeyDraft({ name: 'simple', scopes: ['mcp:use'] })
    assert.equal(noLimits.ok, true)
    if (noLimits.ok) {
      assert.equal(noLimits.payload.expires_in_days, null)
      assert.equal(noLimits.payload.rate_limit_rpm, 0)
    }
  })

  it('validates rate limit policy bounds and formats timestamps', () => {
    assert.equal(
      validateRateLimitDraft({ enabled: true, user_rpm: 0, write_rpm: 60, tenant_rpm: 600 }).ok,
      false,
    )
    assert.equal(
      validateRateLimitDraft({ enabled: true, user_rpm: 120, write_rpm: 60001, tenant_rpm: 600 }).ok,
      false,
    )
    assert.equal(
      validateRateLimitDraft({ enabled: true, user_rpm: 120, write_rpm: 60, tenant_rpm: 300001 }).ok,
      false,
    )
    const ok = validateRateLimitDraft({ enabled: true, user_rpm: 120, write_rpm: 60, tenant_rpm: 600 })
    assert.equal(ok.ok, true)
    assert.equal(formatTimestampShort(null), '—')
    assert.match(formatTimestampShort(1_700_000_000), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/)
  })
})
