import test from 'node:test'
import assert from 'node:assert/strict'

import { safeHttpUrl, quoteShellSingle, escapeSingleQuotedShellArg } from '../src/lib/safe-url.ts'
import { sanitizeDraftForStorage, createInitialOpenApiDraft } from '../src/lib/workbench-protocol.ts'
import { parseCurlCommand } from '../src/lib/curl-parser.ts'
import { generateCodeSnippet } from '../src/lib/codegen.ts'
import { sanitizeInvokeResponseForStorage } from '../src/lib/storage-sanitize.ts'
import { sanitizeMarkdownTree, type SanitizableElement } from '../src/lib/markdown-sanitize.ts'

test('safeHttpUrl allows http/https and rejects dangerous schemes', () => {
  assert.equal(safeHttpUrl('https://example.com/docs'), 'https://example.com/docs')
  assert.equal(safeHttpUrl('http://localhost:8000/api'), 'http://localhost:8000/api')
  assert.equal(safeHttpUrl('javascript:alert(1)'), null)
  assert.equal(safeHttpUrl('JAVASCRIPT:alert(1)'), null)
  assert.equal(safeHttpUrl('data:text/html,<script>alert(1)</script>'), null)
  assert.equal(safeHttpUrl('vbscript:msgbox(1)'), null)
  assert.equal(safeHttpUrl('not a url'), null)
  assert.equal(safeHttpUrl(''), null)
  assert.equal(safeHttpUrl(null), null)
})

test('quoteShellSingle safely escapes single quotes and metacharacters', () => {
  assert.equal(quoteShellSingle("it's $(id) `uname`"), `'it'\\''s $(id) \`uname\`'`)
  assert.equal(escapeSingleQuotedShellArg("a'b"), "a'\\''b")
})

test('sanitizeDraftForStorage scrubs sensitive headers, cookies, and query params', () => {
  const draft = createInitialOpenApiDraft({
    api_id: 'demo',
    name: 'Demo',
    command: '/v1/demo',
    http_method: 'POST',
    fields: [],
  } as any)
  draft.headers = [
    { id: 'h1', key: 'Authorization', value: 'Bearer secret-token', enabled: true },
    { id: 'h2', key: 'X-API-Key', value: 'my-api-key', enabled: true },
    { id: 'h3', key: 'Accept', value: 'application/json', enabled: true },
  ]
  draft.cookies = [{ id: 'c1', key: 'session', value: 'sid-123', enabled: true }]
  draft.queryParams = [
    { id: 'q1', key: 'access_token', value: 'tok-xyz', enabled: true },
    { id: 'q2', key: 'page', value: '2', enabled: true },
  ]

  const sanitized = sanitizeDraftForStorage(draft)!
  assert.equal(sanitized.headers[0].value, '')
  assert.equal(sanitized.headers[1].value, '')
  assert.equal(sanitized.headers[2].value, 'application/json')
  assert.equal(sanitized.cookies[0].value, '')
  assert.equal(sanitized.queryParams[0].value, '')
  assert.equal(sanitized.queryParams[1].value, '2')
})

test('parseCurlCommand extracts Authorization Basic and X-API-Key into authOverride', () => {
  const basic = parseCurlCommand(
    `curl https://api.example.com/v1/items -H "Authorization: Basic ${btoa('alice:s3cr3t')}"`,
  )
  assert.deepEqual(basic.authOverride, { mode: 'basic', username: 'alice', password: 's3cr3t' })
  assert.equal(basic.headers.some((h) => h.key.toLowerCase() === 'authorization'), false)

  const apiKey = parseCurlCommand(
    `curl https://api.example.com/v1/items -H "X-API-Key: k-live-12345"`,
  )
  assert.deepEqual(apiKey.authOverride, {
    mode: 'api_key',
    apiKeyIn: 'header',
    apiKeyName: 'X-API-Key',
    apiKeyValue: 'k-live-12345',
  })
  assert.equal(apiKey.headers.some((h) => h.key.toLowerCase() === 'x-api-key'), false)
})

test('generateCodeSnippet curl output uses single-quote shell escaping', () => {
  const out = generateCodeSnippet('curl', {
    method: 'POST',
    url: 'https://api.example.com/items?name=$(id)',
    headers: [{ key: 'X-Note', value: "bob's" }],
    bodyMode: 'raw',
    bodyText: '{"a":"$(whoami)"}',
  })
  assert.ok(out.includes(`'https://api.example.com/items?name=$(id)'`))
  assert.ok(out.includes(`'X-Note: bob'\\''s'`))
  assert.ok(out.includes(`'{"a":"$(whoami)"}'`))
})

test('sanitizeInvokeResponseForStorage deeply redacts secrets and auth headers', () => {
  const input = {
    access_token: 'tok-secret-1',
    user: {
      apiKey: 'ak-123',
      cookie: 'sid=abc',
      display_name: 'Alice',
    },
    headers: {
      Authorization: 'Bearer xyz',
      'X-Custom': 'Basic dXNlcjpwYXNz',
      Accept: 'application/json',
    },
    items: [{ password: 'pw', label: 'ok' }],
  }
  const out = sanitizeInvokeResponseForStorage(input) as any
  assert.equal(out.access_token, '[redacted]')
  assert.equal(out.user.apiKey, '[redacted]')
  assert.equal(out.user.cookie, '[redacted]')
  assert.equal(out.user.display_name, 'Alice')
  assert.equal(out.headers.Authorization, '[redacted]')
  assert.equal(out.headers['X-Custom'], '[redacted]')
  assert.equal(out.headers.Accept, 'application/json')
  assert.equal(out.items[0].password, '[redacted]')
  assert.equal(out.items[0].label, 'ok')
})

test('sanitizeMarkdownTree strips dangerous tags/attrs and keeps safe elements', () => {
  function makeEl(tagName: string, attrs: Record<string, string>, classes: string[] = []): SanitizableElement & { removed: boolean; attrMap: Map<string, string> } {
    const attrMap = new Map(Object.entries(attrs))
    const el = {
      tagName,
      removed: false,
      attrMap,
      get attributes() {
        return Array.from(attrMap.entries()).map(([name, value]) => ({ name, value }))
      },
      classList: { contains: (cls: string) => classes.includes(cls) },
      remove() {
        el.removed = true
      },
      removeAttribute(name: string) {
        attrMap.delete(name)
      },
      setAttribute(name: string, value: string) {
        attrMap.set(name, value)
      },
    }
    return el
  }

  const script = makeEl('SCRIPT', {})
  const iframe = makeEl('IFRAME', { srcdoc: '<script>alert(1)</script>' })
  const badButton = makeEl('BUTTON', { onclick: 'alert(1)' })
  const copyButton = makeEl('BUTTON', { class: 'markdown-code-copy-btn', 'data-code': 'x', onclick: 'alert(1)' }, ['markdown-code-copy-btn'])
  const svg = makeEl('SVG', { viewbox: '0 0 16 16', onload: 'alert(1)' })
  const img = makeEl('IMG', { src: 'javascript:alert(1)', onerror: 'alert(1)', alt: 'pic' })
  const link = makeEl('A', { href: 'javascript:alert(1)', title: 'bad' })
  const safeLink = makeEl('A', { href: 'https://example.com', target: '_blank', rel: 'noopener noreferrer' })
  const para = makeEl('P', { style: 'color:red' })

  sanitizeMarkdownTree({
    querySelectorAll: () => [script, iframe, badButton, copyButton, svg, img, link, safeLink, para],
  })

  assert.equal(script.removed, true)
  assert.equal(iframe.removed, true)
  assert.equal(badButton.removed, true)
  assert.equal(copyButton.removed, false)
  assert.equal(copyButton.attrMap.has('onclick'), false)
  assert.equal(copyButton.attrMap.get('data-code'), 'x')
  assert.equal(svg.removed, false)
  assert.equal(svg.attrMap.has('onload'), false)
  assert.equal(img.attrMap.has('onerror'), false)
  assert.equal(img.attrMap.get('src'), '#')
  assert.equal(link.attrMap.get('href'), '#')
  assert.equal(safeLink.attrMap.get('href'), 'https://example.com')
  assert.equal(para.attrMap.has('style'), false)
})
