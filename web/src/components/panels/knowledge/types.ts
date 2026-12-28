export interface SharedKbItem {
  kb_id: string
  name: string
  description: string
  tags: string[]
  kb_type: 'document' | 'faq'
  chunk_size: number
  chunk_overlap_lines: number
  retrieval_top_k?: number
  retrieval_min_score?: number
  docs_count: number
  chunks_count: number
  linked_bots_count: number
  stale_vector_docs_count?: number
  updated_at: string
}

export interface SharedKbDoc {
  id: string
  name: string
  folder_path?: string
  file_type: string
  source_type?: 'upload' | 'url' | 'manual' | 'faq' | string
  source_url?: string
  size_formatted: string
  chunks_count: number
  enabled: boolean
  index_status?: 'ready' | 'indexing' | 'failed' | string
  error_message?: string
  vector_indexed?: boolean
  embedding_model?: string
  preview?: string
  tags?: string[]
  created_at: string
}

export interface KbFolderNode {
  path: string
  name: string
  doc_count: number
  total_count: number
  children: KbFolderNode[]
}

export interface KbFolderTree {
  total_count: number
  root_count: number
  folders: KbFolderNode[]
}

export interface SharedKbChunk {
  chunk_index: number
  chunk_id: string
  title: string
  content: string
  enabled: boolean
  token_count: number
  vector_indexed: boolean
}

export interface SharedKbDocDetail {
  doc: SharedKbDoc
  content: string
  editable: boolean
  chunks: SharedKbChunk[]
}

export function sourceTypeLabel(sourceType?: string): string {
  switch (sourceType) {
    case 'url':
      return '网页导入'
    case 'manual':
      return '在线文档'
    case 'faq':
      return 'FAQ'
    default:
      return '文件上传'
  }
}

export function sourceTypeBadgeClass(sourceType?: string): string {
  switch (sourceType) {
    case 'url':
      return 'border-indigo-200 bg-indigo-50 text-indigo-700 dark:border-indigo-800 dark:bg-indigo-950/60 dark:text-indigo-300'
    case 'manual':
      return 'border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300'
    case 'faq':
      return 'border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-800 dark:bg-amber-950/60 dark:text-amber-300'
    default:
      return 'border-slate-200 bg-slate-50 text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300'
  }
}

export function parseTagsInput(raw: string): string[] {
  return Array.from(
    new Set(
      raw
        .split(/[,，\n]+/)
        .map((t) => t.trim())
        .filter(Boolean)
        .slice(0, 16),
    ),
  )
}
