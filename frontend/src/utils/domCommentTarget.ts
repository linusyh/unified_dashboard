export interface DomTargetInfo {
  element: HTMLElement
  selector: string
  tag: string
  label: string
  text: string
  rect: { x: number; y: number; width: number; height: number }
}

const MAJOR_TAGS = new Set([
  'BUTTON',
  'A',
  'INPUT',
  'TEXTAREA',
  'SELECT',
  'SECTION',
  'ARTICLE',
  'ASIDE',
  'HEADER',
  'NAV',
  'TABLE',
  'TR',
  'FORM',
  'PRE',
  'H1',
  'H2',
  'H3',
])

const SKIP_TAGS = new Set(['HTML', 'BODY', 'SCRIPT', 'STYLE', 'SVG', 'PATH', 'LINE', 'POLYLINE', 'CIRCLE', 'RECT'])

export function isCommentUiElement(node: EventTarget | null): boolean {
  if (!(node instanceof Element)) return false
  return Boolean(node.closest('[data-comment-ui="true"]'))
}

function isMajorContainerDiv(el: HTMLElement): boolean {
  if (el.tagName !== 'DIV') return false
  if (el.id === 'root') return false
  const rect = el.getBoundingClientRect()
  if (rect.width < 36 || rect.height < 24) return false
  // Avoid selecting the full-viewport outer flex shell
  if (rect.width >= window.innerWidth - 4 && rect.height >= window.innerHeight - 4) return false

  const cls = typeof el.className === 'string' ? el.className : ''
  if (
    cls.includes('rounded-xl') ||
    cls.includes('rounded-2xl') ||
    cls.includes('rounded-lg') ||
    cls.includes('border') ||
    cls.includes('xterm')
  ) {
    return true
  }
  return false
}

export function resolveMajorDomTarget(rawTarget: EventTarget | null): HTMLElement | null {
  if (!(rawTarget instanceof Element)) return null
  if (isCommentUiElement(rawTarget)) return null

  let cur: Element | null = rawTarget
  while (cur && cur !== document.body && cur !== document.documentElement) {
    if (cur instanceof HTMLElement) {
      if (cur.dataset.commentUi === 'true') return null
      if (cur.dataset.commentAnchor) return cur
      if (!SKIP_TAGS.has(cur.tagName)) {
        const rect = cur.getBoundingClientRect()
        if (rect.width >= 20 && rect.height >= 16) {
          if (MAJOR_TAGS.has(cur.tagName) || isMajorContainerDiv(cur)) {
            return cur
          }
        }
      }
    }
    cur = cur.parentElement
  }
  return null
}

export function buildDurableSelector(el: HTMLElement): string {
  if (el.dataset.commentAnchor) {
    return `[data-comment-anchor="${CSS.escape(el.dataset.commentAnchor)}"]`
  }
  if (el.id && el.id !== 'root') {
    return `#${CSS.escape(el.id)}`
  }

  const parts: string[] = []
  let cur: HTMLElement | null = el
  while (cur && cur !== document.body && parts.length < 7) {
    const tag = cur.tagName.toLowerCase()
    if (cur.id && cur.id !== 'root') {
      parts.unshift(`#${CSS.escape(cur.id)}`)
      break
    }
    if (tag === 'main' || tag === 'aside' || tag === 'header' || tag === 'nav') {
      parts.unshift(tag)
      break
    }
    const parent: HTMLElement | null = cur.parentElement
    if (!parent) {
      parts.unshift(tag)
      break
    }
    const sameTagSiblings = Array.from(parent.children).filter(
      (child) => child.tagName === cur!.tagName,
    )
    if (sameTagSiblings.length > 1) {
      const idx = sameTagSiblings.indexOf(cur) + 1
      parts.unshift(`${tag}:nth-of-type(${idx})`)
    } else {
      parts.unshift(tag)
    }
    cur = parent
  }

  return parts.join(' > ')
}

export function extractElementLabel(el: HTMLElement): { label: string; text: string } {
  const aria = el.getAttribute('aria-label') || el.getAttribute('title') || el.dataset.commentAnchor
  const heading = el.querySelector('h1, h2, h3, h4')?.textContent?.trim()
  const rawText = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim()

  const label =
    (aria && aria.trim()) ||
    (heading && heading.slice(0, 64)) ||
    (rawText && rawText.slice(0, 64)) ||
    `<${el.tagName.toLowerCase()}>`

  return {
    label,
    text: rawText.slice(0, 220),
  }
}

export function inspectDomTarget(el: HTMLElement): DomTargetInfo {
  const r = el.getBoundingClientRect()
  const { label, text } = extractElementLabel(el)
  return {
    element: el,
    selector: buildDurableSelector(el),
    tag: el.tagName.toLowerCase(),
    label,
    text,
    rect: {
      x: Math.round(r.left),
      y: Math.round(r.top),
      width: Math.round(r.width),
      height: Math.round(r.height),
    },
  }
}

export function queryCommentElement(selector: string): HTMLElement | null {
  if (!selector) return null
  try {
    const found = document.querySelector(selector)
    return found instanceof HTMLElement ? found : null
  } catch {
    return null
  }
}
