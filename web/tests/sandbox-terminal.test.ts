import assert from 'node:assert/strict'
import test from 'node:test'

import {
  buildTerminalWsUrl,
  clampTerminalDimensions,
  formatTerminalResizeFrame,
  getTerminalTheme,
  parseTerminalControlFrame,
} from '../src/lib/sandbox-terminal.ts'

test('clampTerminalDimensions enforces PTY safe bounds', () => {
  assert.deepEqual(clampTerminalDimensions(2, 5), { rows: 5, cols: 20 })
  assert.deepEqual(clampTerminalDimensions(999, 999), { rows: 200, cols: 400 })
  assert.deepEqual(clampTerminalDimensions(36.4, 119.6), { rows: 36, cols: 120 })
  assert.deepEqual(clampTerminalDimensions(Number.NaN, Number.POSITIVE_INFINITY), { rows: 24, cols: 80 })
})

test('buildTerminalWsUrl maps http/https to ws/wss and encodes query safely', () => {
  const httpUrl = buildTerminalWsUrl(
    '/api/agent/bots/bot-1/sandbox/terminal/ws',
    'tok+a=b',
    { rows: 40, cols: 120 },
    { protocol: 'http:', host: '127.0.0.1:8000' },
  )
  assert.equal(
    httpUrl,
    'ws://127.0.0.1:8000/api/agent/bots/bot-1/sandbox/terminal/ws?ticket=tok%2Ba%3Db&rows=40&cols=120',
  )
  const httpsUrl = buildTerminalWsUrl(
    'api/agent/bots/bot-2/sandbox/terminal/ws',
    'abc',
    { rows: 1, cols: 10 },
    { protocol: 'https:', host: 'nova.example.com' },
  )
  assert.equal(
    httpsUrl,
    'wss://nova.example.com/api/agent/bots/bot-2/sandbox/terminal/ws?ticket=abc&rows=5&cols=20',
  )
})

test('parseTerminalControlFrame parses valid control frames and ignores junk', () => {
  assert.deepEqual(
    parseTerminalControlFrame('{"type":"ready","session_key":"s1","container_name":"c1","rows":24,"cols":80,"reattached":true,"read_only":true,"backend":"docker"}'),
    {
      type: 'ready',
      session_key: 's1',
      container_name: 'c1',
      rows: 24,
      cols: 80,
      reattached: true,
      read_only: true,
      backend: 'docker',
      gateway_id: undefined,
    },
  )
  assert.deepEqual(parseTerminalControlFrame('{"type":"exit","code":0}'), { type: 'exit', code: 0 })
  assert.deepEqual(
    parseTerminalControlFrame('{"type":"error","code":"read_only","error":"boom"}'),
    { type: 'error', code: 'read_only', error: 'boom' },
  )
  assert.deepEqual(parseTerminalControlFrame('{"type":"pong"}'), { type: 'pong' })
  assert.equal(parseTerminalControlFrame('plain text'), null)
  assert.equal(parseTerminalControlFrame('{"type":"unknown"}'), null)
})

test('formatTerminalResizeFrame clamps and serializes resize payload', () => {
  assert.equal(formatTerminalResizeFrame(40, 120), '{"type":"resize","rows":40,"cols":120}')
  assert.equal(formatTerminalResizeFrame(1, 999), '{"type":"resize","rows":5,"cols":400}')
})

test('getTerminalTheme returns distinct high-contrast dark and light palettes', () => {
  const dark = getTerminalTheme(true)
  const light = getTerminalTheme(false)
  assert.notEqual(dark.background, light.background)
  assert.notEqual(dark.foreground, light.foreground)
  assert.ok(dark.cursor)
  assert.ok(light.cursor)
})
