export const SUPPORTED_KNOWLEDGE_EXTENSIONS = [
  '.md',
  '.txt',
  '.log',
  '.yaml',
  '.yml',
  '.ini',
  '.pdf',
  '.docx',
  '.xlsx',
  '.pptx',
  '.html',
  '.htm',
  '.png',
  '.jpg',
  '.jpeg',
  '.webp',
  '.bmp',
  '.gif',
  '.json',
  '.csv',
  '.tsv',
] as const

export const SUPPORTED_KNOWLEDGE_EXTENSIONS_SET: ReadonlySet<string> = new Set(
  SUPPORTED_KNOWLEDGE_EXTENSIONS,
)

export const SUPPORTED_KNOWLEDGE_ACCEPT = SUPPORTED_KNOWLEDGE_EXTENSIONS.join(',')

const IGNORED_NAMES = new Set(['.ds_store', 'thumbs.db', 'desktop.ini'])
const IGNORED_DIRS = new Set(['__macosx', '.git', 'node_modules', '.svn', '.hg'])

export function shouldSkipKnowledgeFile(relPath: string, fileName: string): boolean {
  const lowerName = (fileName || '').toLowerCase()
  if (!lowerName || IGNORED_NAMES.has(lowerName) || lowerName.startsWith('.')) return true
  const segments = (relPath || '').replace(/\\/g, '/').split('/').filter(Boolean)
  for (let i = 0; i < Math.max(0, segments.length - 1); i += 1) {
    const seg = segments[i].toLowerCase()
    if (IGNORED_DIRS.has(seg) || seg.startsWith('.')) return true
  }
  const dot = lowerName.lastIndexOf('.')
  const ext = dot >= 0 ? lowerName.slice(dot) : ''
  return !SUPPORTED_KNOWLEDGE_EXTENSIONS_SET.has(ext)
}

export function formatRetrievalModeLabel(mode?: string): string {
  switch (mode) {
    case 'hybrid+rerank':
      return '混合检索 + 重排'
    case 'hybrid':
      return 'BM25 + 向量混合'
    case 'bm25':
      return 'BM25 词法'
    default:
      return '自动（BM25 / 混合 RAG）'
  }
}

export function buildKnowledgeSearchPayload(query: string): { query: string } {
  return { query: query.trim() }
}
