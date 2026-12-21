import type { CodegenLanguage } from './codegen.ts'

export interface CodegenLangMeta {
  id: CodegenLanguage
  label: string
  libHint: string
  filename: string
  mime: string
}

export const CODEGEN_LANG_META: Record<CodegenLanguage, CodegenLangMeta> = {
  curl: {
    id: 'curl',
    label: 'cURL',
    libHint: 'Shell CLI',
    filename: 'request.sh',
    mime: 'text/x-shellscript;charset=utf-8',
  },
  python_requests: {
    id: 'python_requests',
    label: 'Python',
    libHint: 'requests',
    filename: 'request.py',
    mime: 'text/x-python;charset=utf-8',
  },
  js_fetch: {
    id: 'js_fetch',
    label: 'JavaScript',
    libHint: 'fetch API',
    filename: 'request.js',
    mime: 'text/javascript;charset=utf-8',
  },
  go_http: {
    id: 'go_http',
    label: 'Go',
    libHint: 'net/http',
    filename: 'main.go',
    mime: 'text/plain;charset=utf-8',
  },
  java_httpclient: {
    id: 'java_httpclient',
    label: 'Java',
    libHint: 'HttpClient',
    filename: 'Request.java',
    mime: 'text/x-java-source;charset=utf-8',
  },
}

export type CodeTokenKind =
  | 'plain'
  | 'keyword'
  | 'string'
  | 'comment'
  | 'number'
  | 'flag'
  | 'url'

export interface CodeToken {
  kind: CodeTokenKind
  text: string
}

const KEYWORDS_BY_LANG: Record<CodegenLanguage, Set<string>> = {
  curl: new Set(['curl']),
  python_requests: new Set([
    'import',
    'from',
    'as',
    'def',
    'return',
    'True',
    'False',
    'None',
    'print',
    'with',
    'if',
    'else',
  ]),
  js_fetch: new Set([
    'const',
    'let',
    'var',
    'await',
    'async',
    'return',
    'function',
    'import',
    'from',
    'true',
    'false',
    'null',
    'fetch',
    'console',
    'JSON',
  ]),
  go_http: new Set([
    'package',
    'import',
    'func',
    'defer',
    'return',
    'if',
    'err',
    'nil',
    'var',
    'true',
    'false',
    'panic',
  ]),
  java_httpclient: new Set([
    'import',
    'public',
    'class',
    'static',
    'void',
    'new',
    'return',
    'throws',
    'var',
    'String',
    'Exception',
    'URI',
    'HttpClient',
    'HttpRequest',
    'HttpResponse',
    'System',
  ]),
}

const HTTP_METHODS = new Set(['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'])

/**
 * Lightweight, safe tokenizer for generated request snippets.
 * Produces typed tokens so React renders syntax highlighting without dangerouslySetInnerHTML.
 */
export function tokenizeCodeLine(line: string, lang: CodegenLanguage): CodeToken[] {
  if (!line) return []
  const tokens: CodeToken[] = []
  const push = (kind: CodeTokenKind, text: string) => {
    if (!text) return
    const prev = tokens[tokens.length - 1]
    if (prev && prev.kind === kind) {
      prev.text += text
    } else {
      tokens.push({ kind, text })
    }
  }

  const trimmed = line.trimStart()
  if (
    (lang === 'curl' || lang === 'python_requests') &&
    trimmed.startsWith('#')
  ) {
    return [{ kind: 'comment', text: line }]
  }
  if (
    (lang === 'js_fetch' || lang === 'go_http' || lang === 'java_httpclient') &&
    trimmed.startsWith('//')
  ) {
    return [{ kind: 'comment', text: line }]
  }

  const keywords = KEYWORDS_BY_LANG[lang]
  let i = 0
  while (i < line.length) {
    const ch = line[i]

    // Quoted strings (double, single, backtick)
    if (ch === '"' || ch === "'" || (lang === 'js_fetch' && ch === '`')) {
      const quote = ch
      let j = i + 1
      while (j < line.length) {
        if (line[j] === '\\' && j + 1 < line.length) {
          j += 2
          continue
        }
        if (line[j] === quote) {
          j += 1
          break
        }
        j += 1
      }
      const literal = line.slice(i, j)
      const isUrl = /^['"`]https?:\/\//i.test(literal)
      push(isUrl ? 'url' : 'string', literal)
      i = j
      continue
    }

    // Inline comment for shell / python / c-family
    if (
      (lang === 'curl' || lang === 'python_requests') &&
      ch === '#' &&
      (i === 0 || /\s/.test(line[i - 1]))
    ) {
      push('comment', line.slice(i))
      break
    }
    if (
      (lang === 'js_fetch' || lang === 'go_http' || lang === 'java_httpclient') &&
      ch === '/' &&
      line[i + 1] === '/'
    ) {
      push('comment', line.slice(i))
      break
    }

    // CLI flags for curl (-X, -H, -d, --request, --header, --data)
    if (lang === 'curl' && ch === '-' && (i === 0 || /\s/.test(line[i - 1]))) {
      let j = i + 1
      while (j < line.length && /[A-Za-z0-9-]/.test(line[j])) j += 1
      if (j > i + 1) {
        push('flag', line.slice(i, j))
        i = j
        continue
      }
    }

    // Identifiers / keywords / HTTP methods
    if (/[A-Za-z_]/.test(ch)) {
      let j = i + 1
      while (j < line.length && /[A-Za-z0-9_]/.test(line[j])) j += 1
      const word = line.slice(i, j)
      if (keywords.has(word)) {
        push('keyword', word)
      } else if (lang === 'curl' && HTTP_METHODS.has(word)) {
        push('flag', word)
      } else {
        push('plain', word)
      }
      i = j
      continue
    }

    // Numbers
    if (/[0-9]/.test(ch)) {
      let j = i + 1
      while (j < line.length && /[0-9.]/.test(line[j])) j += 1
      push('number', line.slice(i, j))
      i = j
      continue
    }

    push('plain', ch)
    i += 1
  }

  return tokens
}
