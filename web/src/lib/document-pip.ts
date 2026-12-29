import { useCallback, useEffect, useRef, useState } from 'react'

interface DocumentPictureInPictureApi {
  requestWindow(options: { width: number; height: number }): Promise<Window>
}

export function isDocumentPipSupported(win?: Window | null): boolean {
  const target = win !== undefined ? win : typeof window !== 'undefined' ? window : null
  if (!target) return false
  const api = (target as Window & { documentPictureInPicture?: DocumentPictureInPictureApi }).documentPictureInPicture
  return Boolean(api && typeof api.requestWindow === 'function' && target.isSecureContext && target.top === target)
}

export function copyDocumentStyles(sourceDoc: Document, destDoc: Document): () => void {
  const base = destDoc.createElement('base')
  base.href = sourceDoc.baseURI
  destDoc.head.appendChild(base)

  for (const sheet of Array.from(sourceDoc.styleSheets)) {
    if (sheet.disabled) continue
    if (sheet.href) {
      const link = destDoc.createElement('link')
      link.rel = 'stylesheet'
      link.href = sheet.href
      link.media = sheet.media.mediaText
      link.disabled = sheet.disabled
      destDoc.head.appendChild(link)
      continue
    }
    try {
      const style = destDoc.createElement('style')
      style.textContent = Array.from(sheet.cssRules, (rule) => rule.cssText).join('\n')
      style.media = sheet.media.mediaText
      destDoc.head.appendChild(style)
    } catch {
      // Ignore cross-origin unreadable stylesheets.
    }
  }

  const syncTheme = () => {
    const pairs: Array<[Element, Element]> = [
      [sourceDoc.documentElement, destDoc.documentElement],
      [sourceDoc.body, destDoc.body],
    ]
    for (const [from, to] of pairs) {
      for (const attr of ['class', 'style', 'data-theme', 'lang', 'dir']) {
        const val = from.getAttribute(attr)
        if (val === null) {
          to.removeAttribute(attr)
        } else {
          to.setAttribute(attr, val)
        }
      }
    }
  }
  syncTheme()

  const observer = new MutationObserver(syncTheme)
  observer.observe(sourceDoc.documentElement, { attributes: true, attributeFilter: ['class', 'style', 'data-theme'] })
  observer.observe(sourceDoc.body, { attributes: true, attributeFilter: ['class', 'style', 'data-theme'] })

  const reset = destDoc.createElement('style')
  reset.textContent =
    'html, body { margin: 0 !important; padding: 0 !important; width: 100% !important; height: 100% !important; overflow: hidden !important; }'
  destDoc.head.appendChild(reset)

  return () => observer.disconnect()
}

export function useDocumentPictureInPicture({
  active,
  title,
  width = 480,
  height = 380,
}: {
  active: boolean
  title: string
  width?: number
  height?: number
}) {
  const [supported] = useState<boolean>(() => isDocumentPipSupported())
  const [target, setTarget] = useState<HTMLElement | null>(null)
  const [opening, setOpening] = useState(false)
  const [failed, setFailed] = useState(false)

  const ownedWindowRef = useRef<Window | null>(null)
  const disposeStylesRef = useRef<(() => void) | null>(null)
  const generationRef = useRef(0)
  const disposedRef = useRef(false)
  const activeRef = useRef(active)
  activeRef.current = active

  const close = useCallback(() => {
    generationRef.current += 1
    setOpening(false)
    setTarget(null)
    disposeStylesRef.current?.()
    disposeStylesRef.current = null
    const win = ownedWindowRef.current
    ownedWindowRef.current = null
    if (win && !win.closed) {
      try {
        win.close()
      } catch {
        // Ignore teardown errors on already-closing PiP window.
      }
    }
  }, [])

  const open = useCallback(async (): Promise<boolean> => {
    if (typeof window === 'undefined' || !isDocumentPipSupported(window)) return false
    if (disposedRef.current || !activeRef.current || opening || ownedWindowRef.current) return false
    const api = (window as Window & { documentPictureInPicture?: DocumentPictureInPictureApi }).documentPictureInPicture
    if (!api) return false

    const gen = ++generationRef.current
    setOpening(true)
    setFailed(false)
    let created: Window | null = null
    try {
      created = await api.requestWindow({ width, height })
      if (disposedRef.current || gen !== generationRef.current || !activeRef.current || created.closed) {
        if (!created.closed) created.close()
        return false
      }
      ownedWindowRef.current = created
      disposeStylesRef.current = copyDocumentStyles(document, created.document)
      created.document.title = title || '实时浏览器'
      const pipWin = created
      pipWin.addEventListener(
        'pagehide',
        () => {
          if (ownedWindowRef.current === pipWin) {
            close()
          }
        },
        { once: true },
      )
      setTarget(pipWin.document.body)
      return true
    } catch {
      if (created && !created.closed) {
        try {
          created.close()
        } catch {
          // Ignore close errors after failed open.
        }
      }
      if (!disposedRef.current && gen === generationRef.current) {
        close()
        setFailed(true)
      }
      return false
    } finally {
      if (gen === generationRef.current) {
        setOpening(false)
      }
    }
  }, [close, height, opening, title, width])

  useEffect(() => {
    if (!active) close()
  }, [active, close])

  useEffect(() => {
    if (ownedWindowRef.current && !ownedWindowRef.current.closed) {
      ownedWindowRef.current.document.title = title || '实时浏览器'
    }
  }, [title])

  useEffect(() => {
    disposedRef.current = false
    return () => {
      disposedRef.current = true
      close()
    }
  }, [close])

  return { supported, target, opening, failed, open, close }
}
