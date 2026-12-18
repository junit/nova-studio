import assert from 'node:assert/strict'
import test from 'node:test'
import vm from 'node:vm'
import React from 'react'

import { compileComponent } from '../scripts/test-mcp-observation.mjs'

const lazyBoundaryScript = await compileComponent('../../common/LazyBoundary')

function loadLazyBoundaryModule() {
  const exports: Record<string, any> = {}
  const mod = { exports }
  lazyBoundaryScript.runInNewContext({
    exports,
    module: mod,
    require(id: string) {
      assert.equal(id, 'react')
      return React
    },
  })
  return mod.exports
}

test('LazyBoundary wraps children in real React.Suspense symbol rather than Fragment', () => {
  assert.ok(React.Suspense, 'React.Suspense symbol should exist')
  const { LazyBoundary } = loadLazyBoundaryModule()

  const child = React.createElement('span', null, 'child')
  const tree = LazyBoundary({ children: child }) as React.ReactElement<{ fallback?: React.ReactNode; children?: React.ReactNode }>
  assert.equal(tree.type, React.Suspense)
  assert.equal(tree.props.fallback, null)
  assert.equal(tree.props.children, child)

  const customFallback = React.createElement('div', null, 'loading')
  const withFallback = LazyBoundary({ children: child, fallback: customFallback }) as React.ReactElement<{ fallback?: React.ReactNode }>
  assert.equal(withFallback.type, React.Suspense)
  assert.equal(withFallback.props.fallback, customFallback)
})

test('lazyComponent returns a lazy React wrapper for dynamic imports', () => {
  const { lazyComponent } = loadLazyBoundaryModule()
  const LazyStub = lazyComponent(async () => ({ default: () => null }))
  assert.ok(LazyStub)
  assert.notEqual(LazyStub.$$typeof, undefined)
})
