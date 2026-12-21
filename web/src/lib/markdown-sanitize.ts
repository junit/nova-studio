export const escapeHtml = (value: unknown): string =>
  String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')

export const sanitizeHref = (value: unknown): string => {
  const href = String(value ?? '').trim()
  if (!href || /^[/\\]{2}/.test(href)) return '#'
  if (/^(https?:|mailto:)/i.test(href)) return href
  if (/^[a-z][a-z0-9+.-]*:/i.test(href)) return '#'
  return href.startsWith('/') || href.startsWith('./') || href.startsWith('../') || href.startsWith('#')
    ? href
    : '#'
}

export const sanitizeImageSrc = (value: unknown): string => {
  const src = String(value ?? '').trim()
  if (/^data:/i.test(src)) {
    const isSafeBase64Image = /^data:image\/(?:png|jpe?g|gif|webp);base64,[a-z0-9+/]+={0,2}$/i.test(src)
    return isSafeBase64Image && src.length <= 10 * 1024 * 1024 ? src : '#'
  }
  return sanitizeHref(src)
}

export const ALLOWED_MARKDOWN_TAGS = new Set([
  'a', 'b', 'blockquote', 'br', 'code', 'del', 'div', 'em', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
  'hr', 'i', 'img', 'input', 'li', 'ol', 'p', 'pre', 's', 'span', 'strong', 'sub', 'sup',
  'table', 'tbody', 'td', 'th', 'thead', 'tr', 'ul',
])

export const ALLOWED_MARKDOWN_ATTRS = new Set([
  'alt', 'checked', 'class', 'colspan', 'data-code', 'data-src', 'disabled', 'href', 'rel',
  'rowspan', 'src', 'start', 'target', 'title', 'type',
])

export const ALLOWED_SVG_TAGS = new Set(['svg', 'path', 'rect', 'circle', 'line', 'polyline', 'polygon'])

export const ALLOWED_SVG_ATTRS = new Set([
  'class', 'viewbox', 'width', 'height', 'fill', 'stroke', 'stroke-width', 'stroke-linecap',
  'stroke-linejoin', 'd', 'x', 'y', 'x1', 'y1', 'x2', 'y2', 'cx', 'cy', 'r', 'rx', 'ry', 'points', 'aria-hidden',
])

export interface SanitizableAttribute {
  name: string
  value: string
}

export interface SanitizableElement {
  tagName: string
  attributes: ArrayLike<SanitizableAttribute>
  classList: { contains(cls: string): boolean }
  remove(): void
  removeAttribute(name: string): void
  setAttribute(name: string, value: string): void
}

export interface SanitizableRoot {
  querySelectorAll(selector: string): ArrayLike<SanitizableElement>
}

/**
 * Enforce an explicit tag/attribute allowlist and safe URL schemes on parsed
 * Markdown HTML before inserting it into the document.
 */
export function sanitizeMarkdownTree(root: SanitizableRoot): void {
  for (const element of Array.from(root.querySelectorAll('*'))) {
    const tag = element.tagName.toLowerCase()
    const isAllowedSvg = ALLOWED_SVG_TAGS.has(tag)
    if (!ALLOWED_MARKDOWN_TAGS.has(tag) && !isAllowedSvg && tag !== 'button') {
      element.remove()
      continue
    }
    if (tag === 'button' && !element.classList.contains('markdown-code-copy-btn')) {
      element.remove()
      continue
    }
    const allowedAttrs = isAllowedSvg ? ALLOWED_SVG_ATTRS : ALLOWED_MARKDOWN_ATTRS
    for (const attribute of Array.from(element.attributes)) {
      const name = attribute.name.toLowerCase()
      if (!allowedAttrs.has(name)) {
        element.removeAttribute(attribute.name)
        continue
      }
      if (name === 'href') {
        element.setAttribute(attribute.name, sanitizeHref(attribute.value))
      } else if (name === 'src') {
        element.setAttribute(attribute.name, sanitizeImageSrc(attribute.value))
      } else if (name === 'type' && tag === 'input' && attribute.value.toLowerCase() !== 'checkbox') {
        element.removeAttribute(attribute.name)
      }
    }
  }
}
