import test from 'node:test'
import assert from 'node:assert/strict'
import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs'
import { join, resolve } from 'node:path'

const REPO_ROOT = resolve(import.meta.dirname, '..', '..')
const PANELS_DIR = join(REPO_ROOT, 'web', 'src', 'components', 'panels')

function collectSourceFiles(dir: string): string[] {
  const results: string[] = []
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry)
    const st = statSync(full)
    if (st.isDirectory()) {
      results.push(...collectSourceFiles(full))
    } else if (/\.(ts|tsx)$/.test(entry)) {
      results.push(full)
    }
  }
  return results
}

test('DESIGN.md exists at repository root and documents core UI guardrails', () => {
  const designPath = join(REPO_ROOT, 'DESIGN.md')
  assert.equal(existsSync(designPath), true, 'Missing repository root DESIGN.md')
  const content = readFileSync(designPath, 'utf-8')
  for (const heading of ['信息架构与顶栏克制', '对话框与操作确认规范', '侧栏与筛选器规范', '三态完整性']) {
    assert.ok(content.includes(heading), `DESIGN.md missing section: ${heading}`)
  }
})

test('panels forbid native blocking browser dialogs (window.confirm/alert/prompt)', () => {
  const files = collectSourceFiles(PANELS_DIR)
  assert.ok(files.length > 0, 'Expected component files under web/src/components/panels')
  const offenders: string[] = []
  for (const filePath of files) {
    const src = readFileSync(filePath, 'utf-8')
    if (/\bwindow\.(confirm|alert|prompt)\s*\(/.test(src)) {
      offenders.push(filePath)
    }
  }
  assert.deepEqual(offenders, [], `Disallowed window.confirm/alert/prompt in: ${offenders.join(', ')}`)
})

test('AgentPanel avoids hardcoded IM sidebar filter tabs or copy', () => {
  const agentPanelPath = join(PANELS_DIR, 'AgentPanel.tsx')
  const src = readFileSync(agentPanelPath, 'utf-8')
  assert.equal(src.includes('腾讯云 IM'), false, 'AgentPanel should derive service labels dynamically')
  assert.equal(/category\s*===\s*['"]im['"]/.test(src), false, 'AgentPanel must not hardcode im category filter')
})
