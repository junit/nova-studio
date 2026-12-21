import { parseCurlCommand } from './curl-parser.ts'
import { quoteShellSingle } from './safe-url.ts'

export type CodegenLanguage =
  | 'curl'
  | 'python_requests'
  | 'js_fetch'
  | 'go_http'
  | 'java_httpclient'

export const CODEGEN_LANGUAGES: Array<{ id: CodegenLanguage; label: string }> = [
  { id: 'curl', label: 'cURL' },
  { id: 'python_requests', label: 'Python' },
  { id: 'js_fetch', label: 'JavaScript' },
  { id: 'go_http', label: 'Go' },
  { id: 'java_httpclient', label: 'Java' },
]

export interface CodegenInput {
  method: string
  url: string
  headers: Array<{ key: string; value: string }>
  bodyMode?: string
  contentType?: string
  bodyText?: string
  formData?: Array<{ key: string; type: 'text' | 'file'; value?: string; filename?: string }>
  urlEncoded?: Array<{ key: string; value: string }>
  binaryFilename?: string
}

export function parseCurlToCodegenInput(curlCommand: string): CodegenInput {
  try {
    const parsed = parseCurlCommand(curlCommand)
    const headers = [...parsed.headers]
    if (parsed.contentType && !headers.some((h) => h.key.toLowerCase() === 'content-type')) {
      headers.unshift({ key: 'Content-Type', value: parsed.contentType })
    }
    if (parsed.cookies.length > 0 && !headers.some((h) => h.key.toLowerCase() === 'cookie')) {
      headers.push({
        key: 'Cookie',
        value: parsed.cookies.map((c) => `${c.key}=${c.value}`).join('; '),
      })
    }
    if (parsed.authOverride?.mode === 'bearer') {
      headers.push({
        key: 'Authorization',
        value: `Bearer ${parsed.authOverride.token || '<token>'}`,
      })
    } else if (parsed.authOverride?.mode === 'basic') {
      headers.push({
        key: 'Authorization',
        value: 'Basic <credentials>',
      })
    }
    return {
      method: parsed.method,
      url: parsed.url,
      headers,
      bodyMode: parsed.bodyMode,
      contentType: parsed.contentType,
      bodyText:
        parsed.bodyMode === 'json' && parsed.bodyJson !== undefined
          ? JSON.stringify(parsed.bodyJson, null, 2)
          : parsed.bodyText,
      formData: parsed.formData,
      urlEncoded: parsed.urlEncoded,
    }
  } catch {
    return {
      method: 'GET',
      url: '',
      headers: [],
      bodyMode: 'none',
    }
  }
}

function escapePy(s: string): string {
  return JSON.stringify(s)
}

function escapeJs(s: string): string {
  return JSON.stringify(s)
}

function escapeGo(s: string): string {
  return JSON.stringify(s)
}

function escapeJava(s: string): string {
  return JSON.stringify(s)
}

export function generateCodeSnippet(
  lang: CodegenLanguage,
  input: CodegenInput,
  rawCurlFallback?: string
): string {
  if (lang === 'curl' && rawCurlFallback) {
    return rawCurlFallback
  }

  const method = (input.method || 'GET').toUpperCase()
  const url = input.url || 'https://api.example.com/'
  const headers = input.headers || []
  const hasBody =
    !['GET', 'HEAD', 'OPTIONS'].includes(method) &&
    input.bodyMode !== 'none' &&
    Boolean(
      input.bodyText ||
        (input.formData && input.formData.length > 0) ||
        (input.urlEncoded && input.urlEncoded.length > 0)
    )

  if (lang === 'curl') {
    const lines = [`curl -X ${method} ${quoteShellSingle(url)}`]
    for (const h of headers) {
      lines.push(`  -H ${quoteShellSingle(`${h.key}: ${h.value}`)}`)
    }
    if (hasBody && input.bodyText) {
      lines.push(`  -d ${quoteShellSingle(input.bodyText)}`)
    }
    return lines.join(' \\\n')
  }

  if (lang === 'python_requests') {
    const lines = ['import requests', '', `url = ${escapePy(url)}`]
    if (headers.length > 0) {
      lines.push('headers = {')
      for (const h of headers) {
        lines.push(`    ${escapePy(h.key)}: ${escapePy(h.value)},`)
      }
      lines.push('}')
    } else {
      lines.push('headers = {}')
    }
    if (hasBody && input.bodyMode === 'urlencoded' && input.urlEncoded) {
      lines.push('data = {')
      for (const u of input.urlEncoded) {
        lines.push(`    ${escapePy(u.key)}: ${escapePy(u.value)},`)
      }
      lines.push('}')
      lines.push(`response = requests.request(${escapePy(method)}, url, headers=headers, data=data, timeout=30)`)
    } else if (hasBody && input.bodyMode === 'form-data' && input.formData) {
      lines.push('data = {')
      for (const f of input.formData) {
        if (f.type === 'text') lines.push(`    ${escapePy(f.key)}: ${escapePy(f.value || '')},`)
      }
      lines.push('}')
      const files = input.formData.filter((f) => f.type === 'file')
      if (files.length > 0) {
        lines.push('files = {')
        for (const f of files) {
          lines.push(`    ${escapePy(f.key)}: open(${escapePy(f.filename || 'file.bin')}, "rb"),`)
        }
        lines.push('}')
        lines.push(`response = requests.request(${escapePy(method)}, url, headers=headers, data=data, files=files, timeout=30)`)
      } else {
        lines.push(`response = requests.request(${escapePy(method)}, url, headers=headers, data=data, timeout=30)`)
      }
    } else if (hasBody && input.bodyText) {
      lines.push(`payload = ${escapePy(input.bodyText)}`)
      lines.push(`response = requests.request(${escapePy(method)}, url, headers=headers, data=payload.encode("utf-8"), timeout=30)`)
    } else {
      lines.push(`response = requests.request(${escapePy(method)}, url, headers=headers, timeout=30)`)
    }
    lines.push('print(response.status_code)')
    lines.push('print(response.text)')
    return lines.join('\n')
  }

  if (lang === 'js_fetch') {
    const lines: string[] = [`const response = await fetch(${escapeJs(url)}, {`, `  method: ${escapeJs(method)},`]
    if (headers.length > 0) {
      lines.push('  headers: {')
      for (const h of headers) {
        lines.push(`    ${escapeJs(h.key)}: ${escapeJs(h.value)},`)
      }
      lines.push('  },')
    }
    if (hasBody && input.bodyMode === 'urlencoded' && input.urlEncoded) {
      const pairs = input.urlEncoded.map((u) => `${encodeURIComponent(u.key)}=${encodeURIComponent(u.value)}`).join('&')
      lines.push(`  body: new URLSearchParams(${escapeJs(pairs)}),`)
    } else if (hasBody && input.bodyText) {
      lines.push(`  body: ${escapeJs(input.bodyText)},`)
    }
    lines.push('})')
    lines.push('const text = await response.text()')
    lines.push('console.log(response.status, text)')
    return lines.join('\n')
  }

  if (lang === 'go_http') {
    const needsStrings = hasBody && Boolean(input.bodyText)
    const lines = [
      'package main',
      '',
      'import (',
      '    "fmt"',
      '    "io"',
      '    "net/http"',
      ...(needsStrings ? ['    "strings"'] : []),
      ')',
      '',
      'func main() {',
    ]
    if (needsStrings) {
      lines.push(`    body := strings.NewReader(${escapeGo(input.bodyText || '')})`)
      lines.push(`    req, err := http.NewRequest(${escapeGo(method)}, ${escapeGo(url)}, body)`)
    } else {
      lines.push(`    req, err := http.NewRequest(${escapeGo(method)}, ${escapeGo(url)}, nil)`)
    }
    lines.push('    if err != nil { panic(err) }')
    for (const h of headers) {
      lines.push(`    req.Header.Set(${escapeGo(h.key)}, ${escapeGo(h.value)})`)
    }
    lines.push('    resp, err := http.DefaultClient.Do(req)')
    lines.push('    if err != nil { panic(err) }')
    lines.push('    defer resp.Body.Close()')
    lines.push('    data, _ := io.ReadAll(resp.Body)')
    lines.push('    fmt.Println(resp.StatusCode, string(data))')
    lines.push('}')
    return lines.join('\n')
  }

  // java_httpclient
  const lines = [
    'import java.net.URI;',
    'import java.net.http.HttpClient;',
    'import java.net.http.HttpRequest;',
    'import java.net.http.HttpResponse;',
    '',
    'HttpClient client = HttpClient.newHttpClient();',
    'HttpRequest.Builder builder = HttpRequest.newBuilder()',
    `    .uri(URI.create(${escapeJava(url)}))`,
  ]
  for (const h of headers) {
    lines.push(`    .header(${escapeJava(h.key)}, ${escapeJava(h.value)})`)
  }
  if (hasBody && input.bodyText) {
    lines.push(`    .method(${escapeJava(method)}, HttpRequest.BodyPublishers.ofString(${escapeJava(input.bodyText)}));`)
  } else {
    lines.push(`    .method(${escapeJava(method)}, HttpRequest.BodyPublishers.noBody());`)
  }
  lines.push('HttpResponse<String> response = client.send(builder.build(), HttpResponse.BodyHandlers.ofString());')
  lines.push('System.out.println(response.statusCode());')
  lines.push('System.out.println(response.body());')
  return lines.join('\n')
}
