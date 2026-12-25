import assert from 'node:assert/strict'
import test from 'node:test'
import {
  sanitizeDraftForStorage,
  sanitizeJsonTextForStorage,
  sanitizeUrlForStorage,
} from '../src/lib/workbench-protocol.ts'
import { mapHistoryEntryToChatMessage } from '../src/components/panels/agent/runUtils.ts'

test('P0-2 sanitizeUrlForStorage strips embedded credentials and sensitive query tokens', () => {
  const cleaned = sanitizeUrlForStorage(
    'https://admin:supersecret@api.example.com/v1/items?page=2&api_key=sk-1234&access_token=abc&sig_other=keep'
  )
  assert.ok(!cleaned.includes('supersecret'))
  assert.ok(!cleaned.includes('sk-1234'))
  assert.ok(!cleaned.includes('abc'))
  assert.ok(cleaned.includes('page=2'))
  assert.ok(cleaned.includes('sig_other=keep'))
  assert.equal(sanitizeUrlForStorage('/api/test?token=xyz&ok=1'), '/api/test?token=&ok=1')
})

test('P0-2 sanitizeJsonTextForStorage redacts sensitive keys and drops broken sensitive payloads', () => {
  const redacted = sanitizeJsonTextForStorage(
    JSON.stringify({ user: 'alice', api_key: 'sk-secret', nested: { password: 'pw', ok: true } })
  )
  assert.ok(!redacted.includes('sk-secret'))
  assert.ok(!redacted.includes('"pw"'))
  assert.ok(redacted.includes('"alice"'))
  assert.equal(sanitizeJsonTextForStorage('{not-json "access_token":"leak"'), '')
})

test('P0-2 sanitizeDraftForStorage blanks sensitive bodyUrlEncoded, text bodyFormData, and bodyJsonText', () => {
  const draft: any = {
    pathParams: {},
    queryParams: [{ id: 'q1', enabled: true, key: 'token', value: 'secret-q' }],
    headers: [{ id: 'h1', enabled: true, key: 'Authorization', value: 'Bearer secret-h' }],
    cookies: [{ id: 'c1', enabled: true, key: 'sid', value: 'cookie-val' }],
    auth: { mode: 'bearer', apiKeyIn: 'header', apiKeyName: 'X-API-Key' },
    bodyMode: 'json',
    contentType: 'application/json',
    bodyJsonText: JSON.stringify({ secret: 'top-secret', name: 'demo' }),
    bodyJsonError: null,
    bodyRawText: '',
    bodyUrlEncoded: [
      { id: 'u1', enabled: true, key: 'client_secret', value: 'u-secret' },
      { id: 'u2', enabled: true, key: 'name', value: 'public' },
    ],
    bodyFormData: [
      { id: 'f1', enabled: true, type: 'text', key: 'password', value: 'f-secret' },
      { id: 'f2', enabled: true, type: 'text', key: 'note', value: 'keep' },
      { id: 'f3', enabled: true, type: 'file', key: 'upload', value: '', dataBase64: 'AAAA', filename: 'a.bin', fileSize: 3 },
    ],
    bodyBinary: { filename: 'b.bin', dataBase64: 'BBBB', size: 3 },
  }
  const clean = sanitizeDraftForStorage(draft)!
  assert.equal(clean.queryParams[0].value, '')
  assert.equal(clean.headers[0].value, '')
  assert.equal(clean.cookies[0].value, '')
  assert.equal(clean.auth.mode, 'inherit')
  assert.equal(clean.bodyBinary, null)
  assert.equal(clean.bodyUrlEncoded[0].value, '')
  assert.equal(clean.bodyUrlEncoded[1].value, 'public')
  assert.equal(clean.bodyFormData[0].value, '')
  assert.equal(clean.bodyFormData[1].value, 'keep')
  assert.equal(clean.bodyFormData[2].dataBase64, undefined)
  assert.ok(!clean.bodyJsonText.includes('top-secret'))
  assert.ok(clean.bodyJsonText.includes('demo'))
})

test('P1-2 mapHistoryEntryToChatMessage normalizes statuses and honors forceDoneStatus', () => {
  const errMsg = mapHistoryEntryToChatMessage({
    id: 'm1',
    role: 'assistant',
    content: 'partial',
    metadata: {
      interrupted: true,
      code_blocks: [{ step: 1, status: 'running' }],
      execution_logs: [{ step: 1, status: 'failed' }],
      citations: [{ id: 1 }],
      browser_events: [{ kind: 'open' }],
    },
  })
  assert.equal(errMsg.streamStatus, 'error')
  assert.equal(errMsg.codeBlocks[0].status, 'success')
  assert.equal(errMsg.executionLogs[0].status, 'error')
  assert.equal(errMsg.citations.length, 1)
  assert.equal(errMsg.browserEvents.length, 1)

  const forced = mapHistoryEntryToChatMessage(
    { id: 'm2', role: 'assistant', content: 'ok', metadata: { error: true } },
    { forceDoneStatus: true }
  )
  assert.equal(forced.streamStatus, 'done')
})
