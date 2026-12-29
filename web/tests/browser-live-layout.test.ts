import test from 'node:test'
import assert from 'node:assert/strict'
import {
  BROWSER_DESKTOP_ASPECT,
  DEFAULT_PIP_WIDTH,
  MIN_EXPANDED_WIDTH,
  computeBrowserExpandedWidth,
  computeBrowserPipWidth,
  computeBrowserResizedWidth,
  extractDisplayHost,
  formatLocalBrowserActionLabel,
  resolveFrontendBrowserBackend,
  resolveNextBrowserViewMode,
} from '../src/lib/browser-live-layout.ts'
import { isDocumentPipSupported } from '../src/lib/document-pip.ts'

const VIEWPORTS: Array<{ name: string; w: number; h: number; chrome: number }> = [
  { name: '1920x1080 desktop', w: 1920, h: 1080, chrome: 46 },
  { name: '1440x900 laptop', w: 1440, h: 900, chrome: 46 },
  { name: '1440x800 short laptop', w: 1440, h: 800, chrome: 82 },
  { name: '1280x720 HD', w: 1280, h: 720, chrome: 46 },
  { name: '2560x1080 ultrawide', w: 2560, h: 1080, chrome: 46 },
  { name: '390x844 mobile', w: 390, h: 844, chrome: 46 },
]

test('computeBrowserExpandedWidth always preserves 16:10 fit without viewport overflow', () => {
  for (const vp of VIEWPORTS) {
    const margin = vp.w < 640 ? 16 : 32
    const width = computeBrowserExpandedWidth(vp.w, vp.h, vp.chrome)
    const stageHeight = width / BROWSER_DESKTOP_ASPECT
    const totalHeight = stageHeight + vp.chrome
    assert.ok(width <= vp.w - margin, `${vp.name}: width ${width} > ${vp.w - margin}`)
    assert.ok(
      totalHeight <= vp.h - margin + 1,
      `${vp.name}: totalHeight ${totalHeight} > ${vp.h - margin}`,
    )
    assert.ok(width >= 240, `${vp.name}: width ${width} too small`)
  }
})

test('computeBrowserExpandedWidth caps wide monitors at 1280px native desktop width', () => {
  assert.equal(computeBrowserExpandedWidth(2560, 1080, 46), 1280)
  assert.equal(computeBrowserExpandedWidth(1920, 1080, 46), 1280)
})

test('computeBrowserPipWidth stays compact on desktop and fits mobile cleanly', () => {
  assert.equal(DEFAULT_PIP_WIDTH, 380)
  assert.equal(computeBrowserPipWidth(1440, 900, 46), DEFAULT_PIP_WIDTH)
  const mobileW = computeBrowserPipWidth(390, 844, 46)
  assert.equal(mobileW, 374)
  assert.ok(mobileW / BROWSER_DESKTOP_ASPECT + 46 <= 844 - 16)
})

test('computeBrowserResizedWidth projects horizontal and vertical drags and clamps bounds', () => {
  const expandedW = computeBrowserResizedWidth(800, 120, 0, 1440, 900, 46)
  assert.equal(expandedW, 920)

  const verticalDragW = computeBrowserResizedWidth(800, 0, 50, 1440, 900, 46)
  assert.equal(verticalDragW, 880)

  const clampedMin = computeBrowserResizedWidth(800, -1000, 0, 1440, 900, 46)
  assert.equal(clampedMin, MIN_EXPANDED_WIDTH)

  const clampedMax = computeBrowserResizedWidth(800, 2000, 0, 1280, 720, 46)
  assert.equal(clampedMax, computeBrowserExpandedWidth(1280, 720, 46))
})

test('extractDisplayHost returns hostname only for http(s) URLs', () => {
  assert.equal(extractDisplayHost('https://github.com/org/repo?tab=readme'), 'github.com')
  assert.equal(extractDisplayHost('http://127.0.0.1:8000/test'), '127.0.0.1')
  assert.equal(extractDisplayHost('about:blank'), '')
  assert.equal(extractDisplayHost(''), '')
  assert.equal(extractDisplayHost('not a url'), '')
})

test('isDocumentPipSupported checks secure top-level documentPictureInPicture API', () => {
  const okWin = {
    isSecureContext: true,
    documentPictureInPicture: { requestWindow: async () => ({}) },
  } as unknown as Window
  ;(okWin as any).top = okWin
  assert.equal(isDocumentPipSupported(okWin), true)

  const iframeWin = {
    isSecureContext: true,
    documentPictureInPicture: { requestWindow: async () => ({}) },
    top: {},
  } as unknown as Window
  assert.equal(isDocumentPipSupported(iframeWin), false)

  const insecureWin = {
    isSecureContext: false,
    documentPictureInPicture: { requestWindow: async () => ({}) },
  } as unknown as Window
  ;(insecureWin as any).top = insecureWin
  assert.equal(isDocumentPipSupported(insecureWin), false)

  assert.equal(isDocumentPipSupported(null), false)
})

test('resolveNextBrowserViewMode defaults to pip and remembers last open mode', () => {
  assert.equal(resolveNextBrowserViewMode('minimized', 'pip'), 'pip')
  assert.equal(resolveNextBrowserViewMode('pip', 'pip'), 'minimized')
  assert.equal(resolveNextBrowserViewMode('expanded', 'expanded'), 'minimized')
  assert.equal(resolveNextBrowserViewMode('minimized', 'expanded'), 'expanded')
})

test('resolveFrontendBrowserBackend mirrors backend precedence and fallbacks', () => {
  assert.equal(
    resolveFrontendBrowserBackend({ localConnected: true, sandboxEnabled: true }),
    'local',
  )
  assert.equal(
    resolveFrontendBrowserBackend({ preferred: 'sandbox', localConnected: true, sandboxEnabled: true }),
    'sandbox',
  )
  assert.equal(
    resolveFrontendBrowserBackend({ preferred: 'sandbox', localConnected: true, sandboxEnabled: false }),
    'local',
  )
  assert.equal(
    resolveFrontendBrowserBackend({ requested: 'sandbox', localConnected: true, sandboxEnabled: false }),
    'none',
  )
  assert.equal(
    resolveFrontendBrowserBackend({ requested: 'local', localConnected: false, sandboxEnabled: true }),
    'none',
  )
  assert.equal(
    resolveFrontendBrowserBackend({ localConnected: false, sandboxEnabled: true }),
    'sandbox',
  )
  assert.equal(
    resolveFrontendBrowserBackend({ localConnected: false, sandboxEnabled: false }),
    'none',
  )
})

test('formatLocalBrowserActionLabel maps known actions and hides unknown values', () => {
  assert.equal(formatLocalBrowserActionLabel('open'), '打开网页')
  assert.equal(formatLocalBrowserActionLabel('press'), '按键操作')
  assert.equal(formatLocalBrowserActionLabel('scroll'), '滚动页面')
  assert.equal(formatLocalBrowserActionLabel('network_logs'), '读取网络日志')
  assert.equal(formatLocalBrowserActionLabel('unknown_xyz'), '')
})
