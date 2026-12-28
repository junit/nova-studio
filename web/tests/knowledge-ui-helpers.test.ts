import test from 'node:test'
import assert from 'node:assert/strict'
import {
  SUPPORTED_KNOWLEDGE_ACCEPT,
  SUPPORTED_KNOWLEDGE_EXTENSIONS,
  buildKnowledgeSearchPayload,
  formatRetrievalModeLabel,
  shouldSkipKnowledgeFile,
} from '../src/components/panels/knowledge/constants.ts'

test('supported knowledge extensions include backend text and image formats', () => {
  for (const ext of [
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
  ]) {
    assert.ok(
      SUPPORTED_KNOWLEDGE_EXTENSIONS.includes(ext as (typeof SUPPORTED_KNOWLEDGE_EXTENSIONS)[number]),
      `missing extension ${ext}`,
    )
    assert.ok(SUPPORTED_KNOWLEDGE_ACCEPT.includes(ext), `accept string missing ${ext}`)
  }
})

test('shouldSkipKnowledgeFile accepts valid docs and rejects unsupported or hidden paths', () => {
  assert.equal(shouldSkipKnowledgeFile('ops/app.log', 'app.log'), false)
  assert.equal(shouldSkipKnowledgeFile('cfg/settings.yaml', 'settings.yaml'), false)
  assert.equal(shouldSkipKnowledgeFile('cfg/settings.yml', 'settings.yml'), false)
  assert.equal(shouldSkipKnowledgeFile('cfg/app.ini', 'app.ini'), false)
  assert.equal(shouldSkipKnowledgeFile('data/table.tsv', 'table.tsv'), false)
  assert.equal(shouldSkipKnowledgeFile('img/diagram.bmp', 'diagram.bmp'), false)
  assert.equal(shouldSkipKnowledgeFile('img/anim.gif', 'anim.gif'), false)
  assert.equal(shouldSkipKnowledgeFile('docs/guide.PDF', 'guide.PDF'), false)
  assert.equal(shouldSkipKnowledgeFile('docs/manual.docx', 'manual.docx'), false)

  assert.equal(shouldSkipKnowledgeFile('bin/tool.exe', 'tool.exe'), true)
  assert.equal(shouldSkipKnowledgeFile('.DS_Store', '.DS_Store'), true)
  assert.equal(shouldSkipKnowledgeFile('docs/.hidden.md', '.hidden.md'), true)
  assert.equal(shouldSkipKnowledgeFile('.git/README.md', 'README.md'), true)
  assert.equal(shouldSkipKnowledgeFile('node_modules/pkg/README.md', 'README.md'), true)
  assert.equal(shouldSkipKnowledgeFile('__MACOSX/a.md', 'a.md'), true)
})

test('buildKnowledgeSearchPayload trims query and omits hardcoded top_k/min_score', () => {
  const payload = buildKnowledgeSearchPayload('  502 排查步骤  ')
  assert.deepEqual(payload, { query: '502 排查步骤' })
  assert.equal('top_k' in payload, false)
  assert.equal('min_score' in payload, false)
})

test('formatRetrievalModeLabel formats all known retrieval modes', () => {
  assert.equal(formatRetrievalModeLabel('hybrid+rerank'), '混合检索 + 重排')
  assert.equal(formatRetrievalModeLabel('hybrid'), 'BM25 + 向量混合')
  assert.equal(formatRetrievalModeLabel('bm25'), 'BM25 词法')
  assert.equal(formatRetrievalModeLabel(undefined), '自动（BM25 / 混合 RAG）')
  assert.equal(formatRetrievalModeLabel('unknown'), '自动（BM25 / 混合 RAG）')
})
