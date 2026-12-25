import assert from 'node:assert/strict'
import test from 'node:test'
import { parseMcpJsonConfig } from '../src/lib/mcp-json-parser.ts'

test('parseMcpJsonConfig parses mcpServers wrapper with bearer token and SSE inference', () => {
  const result = parseMcpJsonConfig(JSON.stringify({
    mcpServers: {
      github: {
        url: 'https://api.example.com/mcp/sse',
        headers: {
          Authorization: 'Bearer ghp_secret123',
        },
      },
    },
  }))
  assert.equal(result.ok, true)
  if (!result.ok) return
  assert.deepEqual(result.data, {
    name: 'github',
    transport: 'sse',
    url: 'https://api.example.com/mcp/sse',
    authType: 'bearer',
    secretValue: 'ghp_secret123',
  })
})

test('parseMcpJsonConfig parses bare object with X-API-Key header', () => {
  const result = parseMcpJsonConfig(JSON.stringify({
    name: 'orders',
    url: 'https://orders.example.com/mcp',
    headers: {
      'X-API-Key': 'k_live_999',
    },
  }))
  assert.equal(result.ok, true)
  if (!result.ok) return
  assert.deepEqual(result.data, {
    name: 'orders',
    transport: 'streamable-http',
    url: 'https://orders.example.com/mcp',
    authType: 'api-key',
    apiKeyHeader: 'X-API-Key',
    secretValue: 'k_live_999',
  })
})

test('parseMcpJsonConfig detects multiple custom headers', () => {
  const result = parseMcpJsonConfig(JSON.stringify({
    servers: {
      crm: {
        url: 'https://crm.example.com/mcp',
        headers: {
          'X-Tenant-Id': 't1',
          'X-App-Key': 'abc',
        },
      },
    },
  }))
  assert.equal(result.ok, true)
  if (!result.ok) return
  assert.equal(result.data.authType, 'headers')
  assert.deepEqual(result.data.customHeaders, [
    { key: 'X-Tenant-Id', value: 't1' },
    { key: 'X-App-Key', value: 'abc' },
  ])
})

test('parseMcpJsonConfig rejects invalid JSON and gives stdio hint', () => {
  const bad = parseMcpJsonConfig('{not json')
  assert.equal(bad.ok, false)

  const stdio = parseMcpJsonConfig(JSON.stringify({
    mcpServers: {
      local: { command: 'npx', args: ['-y', '@modelcontextprotocol/server-filesystem'] },
    },
  }))
  assert.equal(stdio.ok, false)
  if (!stdio.ok) {
    assert.match(stdio.error, /stdio/)
  }
})
