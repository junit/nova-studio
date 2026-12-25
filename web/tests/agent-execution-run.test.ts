import assert from 'node:assert/strict'
import test from 'node:test'
import { compileComponent } from '../scripts/test-mcp-observation.mjs'

const compiled = await compileComponent('AgentMessageCards')

function renderExecutionRun(initialProps: Record<string, unknown>) {
  const hooks: Array<{ kind: string; value?: unknown; dependencies?: unknown[] }> = []
  const effects: Array<() => void> = []
  let cursor = 0
  let dirty = true
  let tree: any

  const changed = (before: unknown[] | undefined, after: unknown[] | undefined) =>
    !before || !after || before.length !== after.length || after.some((v, i) => !Object.is(v, before[i]))

  const jsx = (type: unknown, props: Record<string, unknown> | null, key?: unknown) => ({
    type,
    props: props || {},
    key,
  })

  const react = {
    useState(initial: unknown) {
      const idx = cursor++
      if (!hooks[idx]) {
        hooks[idx] = { kind: 'state', value: typeof initial === 'function' ? (initial as () => unknown)() : initial }
      }
      const slot = hooks[idx]
      return [
        slot.value,
        (update: unknown) => {
          const next = typeof update === 'function' ? (update as (prev: unknown) => unknown)(slot.value) : update
          if (!Object.is(next, slot.value)) {
            slot.value = next
            dirty = true
          }
        },
      ]
    },
    useMemo(factory: () => unknown, dependencies: unknown[]) {
      const idx = cursor++
      if (!hooks[idx]) hooks[idx] = { kind: 'memo' }
      const slot = hooks[idx]
      if (changed(slot.dependencies, dependencies)) {
        slot.dependencies = dependencies?.slice()
        slot.value = factory()
      }
      return slot.value
    },
    useEffect(callback: () => void, dependencies: unknown[]) {
      const idx = cursor++
      if (!hooks[idx]) hooks[idx] = { kind: 'effect' }
      const slot = hooks[idx]
      if (changed(slot.dependencies, dependencies)) {
        slot.dependencies = dependencies?.slice()
        effects.push(callback)
      }
    },
    useRef(initial: unknown) {
      const idx = cursor++
      if (!hooks[idx]) hooks[idx] = { kind: 'ref', value: { current: initial } }
      return hooks[idx].value
    },
    useCallback(fn: unknown) {
      return fn
    },
  }

  const modules: Record<string, unknown> = {
    react: { default: react, ...react },
    'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'Fragment' },
    'lucide-react': new Proxy({}, { get: (_t, name) => String(name) }),
    '@/components/common/MarkdownView': { MarkdownView: 'MarkdownView' },
    '@/components/common/LazyBoundary': { LazyBoundary: 'LazyBoundary', lazyComponent: () => 'AgentTopologyViewer' },
    '@/components/agent/AgentTopologyViewer': { AgentTopologyViewer: 'AgentTopologyViewer' },
  }

  const mod = { exports: {} as Record<string, (...args: unknown[]) => any> }
  compiled.runInNewContext({
    module: mod,
    exports: mod.exports,
    require: (id: string) => {
      if (!(id in modules)) throw new Error(`unexpected module: ${id}`)
      return modules[id]
    },
    console,
  })

  const { AgentExecutionRun, buildAgentRunFromMessage } = mod.exports

  function render(props = initialProps) {
    dirty = true
    for (let i = 0; dirty || effects.length; i++) {
      assert.ok(i < 20, 'Effects did not settle')
      cursor = 0
      dirty = false
      tree = AgentExecutionRun(props)
      while (effects.length) {
        effects.shift()?.()
      }
    }
  }

  function elements(node: any = tree): any[] {
    if (!node || typeof node !== 'object') return []
    if (Array.isArray(node)) return node.flatMap((item) => elements(item))
    if (typeof node.type === 'function') return elements(node.type(node.props))
    return [
      node,
      ...[node.props?.children]
        .flat(Infinity)
        .filter((child) => child && typeof child === 'object')
        .flatMap((child) => elements(child)),
    ]
  }

  const textOf = (node: any): string =>
    elements(node)
      .flatMap((el) => [el.props?.children].flat(Infinity))
      .filter((v) => typeof v === 'string' || typeof v === 'number')
      .map(String)
      .join(' ')

  render(initialProps)
  return { tree: () => tree, render, elements, textOf, buildAgentRunFromMessage }
}

test('pure thought run renders lightweight thought bar with historical elapsed fallback and no step chrome', () => {
  const host = renderExecutionRun({
    run: { status: 'completed', isPureThought: true, steps: [{ step: 1, status: 'success', title: '步骤 1', thoughtSummary: '先核对参数' }], elapsedSeconds: 3.4 },
    isStreaming: false,
    onCopyText: () => {},
    copiedId: null,
  })

  const built = host.buildAgentRunFromMessage({
    thought: '先核对参数，无需调用接口',
    isStreaming: false,
    metadata: { metrics: { elapsed_seconds: 4.2 } },
  })
  assert.equal(built.isPureThought, true)
  assert.equal(built.elapsedSeconds, 4.2)

  host.render({ run: built, isStreaming: false, onCopyText: () => {}, copiedId: null })
  const fullText = host.textOf(host.tree())
  assert.match(fullText, /已深度思考 · 4\.2s/)
  assert.equal(fullText.includes('分析执行过程'), false)
  assert.equal(fullText.includes('第 1 步'), false)

  // Clicking expands directly to MarkdownView without extra step wrapper.
  const toggleBtn = host.elements().find((el) => el.type === 'button')
  assert.ok(toggleBtn)
  toggleBtn.props.onClick()
  host.render({ run: built, isStreaming: false, onCopyText: () => {}, copiedId: null })
  const md = host.elements().find((el) => el.type === 'MarkdownView')
  assert.equal(md.props.content, '先核对参数，无需调用接口')
})

test('streaming multi-step run bounds container height and focuses only active step while keeping finished metrics inline', () => {
  const run = {
    status: 'running' as const,
    isPureThought: false,
    steps: [
      {
        step: 1,
        status: 'success' as const,
        title: '查询活跃群组',
        thoughtSummary: '第一步先查列表',
        code: 'res = im_call("group/get")\nprint(res)',
        output: JSON.stringify({ ActionStatus: 'OK', ErrorCode: 0, GroupIdList: ['g1', 'g2'] }),
      },
      {
        step: 2,
        status: 'running' as const,
        title: '拉取群成员详情',
        thoughtSummary: '第二步拉取详情',
        code: 'detail = im_call("group/info")',
      },
    ],
  }

  const host = renderExecutionRun({
    run,
    isStreaming: true,
    currentStreamingStep: 2,
    streamingStage: 'executing',
    onCopyText: () => {},
    copiedId: null,
  })

  const fullText = host.textOf(host.tree())
  assert.match(fullText, /正在拉取群成员详情（第 2 步）/)
  // Step 1 collapsed -> shows inline metric pill in header, hides step 1's thought/output details.
  assert.match(fullText, /群组数\s*:\s*2 个/)
  assert.equal(
    host.elements().some((el) => el.type === 'MarkdownView' && el.props.content === '第一步先查列表'),
    false,
  )
  // Step 2 expanded -> shows step 2 thought and bounded scroll container.
  assert.ok(
    host.elements().some((el) => el.type === 'MarkdownView' && el.props.content === '第二步拉取详情'),
  )
  assert.ok(
    host.elements().some((el) => typeof el.props?.className === 'string' && el.props.className.includes('max-h-72 overflow-y-auto')),
  )
})

test('completed multi-step run collapses code and success output by default while auto-expanding errors', () => {
  const run = {
    status: 'failed' as const,
    isPureThought: false,
    elapsedSeconds: 5.1,
    steps: [
      {
        step: 1,
        status: 'success' as const,
        title: '获取直播流状态',
        thoughtSummary: '查状态正常',
        code: 'print(live_call("DescribeLiveStreamState"))',
        output: JSON.stringify({ ActionStatus: 'OK', TotalCount: 7 }),
      },
      {
        step: 2,
        status: 'error' as const,
        title: '断开推流',
        thoughtSummary: '尝试断流',
        code: 'print(live_call("DropLiveStream"))',
        output: 'Exception: permission denied',
      },
    ],
  }

  const props = { run, isStreaming: false, onCopyText: () => {}, copiedId: null }
  const host = renderExecutionRun(props)

  // Open overview manually (completed runs default to collapsed overview).
  const overviewBtn = host.elements().find((el) => el.type === 'button')
  assert.ok(overviewBtn)
  overviewBtn.props.onClick()
  host.render(props)

  // Initially, Python code <pre> is NOT rendered for either step; only step 2's error output <pre> auto-expands.
  const preBlocksBefore = host.elements().filter((el) => el.type === 'pre')
  assert.equal(preBlocksBefore.length, 1)
  assert.match(host.textOf(preBlocksBefore[0]), /Exception: permission denied/)
  assert.match(host.textOf(host.tree()), /记录总数\s*:\s*7/)

  // Clicking step 1's "执行代码 · Python" button expands code on demand.
  const codeToggleBtn = host.elements().find(
    (el) => el.type === 'button' && host.textOf(el).includes('执行代码 · Python'),
  )
  assert.ok(codeToggleBtn)
  codeToggleBtn.props.onClick()
  host.render(props)

  const preBlocksAfter = host.elements().filter((el) => el.type === 'pre')
  assert.equal(preBlocksAfter.length, 2)
  assert.ok(preBlocksAfter.some((el) => host.textOf(el).includes('DescribeLiveStreamState')))
})
