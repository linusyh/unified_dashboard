/**
 * Remark plugin: bare `file:///…` URLs in text become links (GFM only autolinks http, www and
 * email). Agents list the files they wrote that way; links open in Files and show images.
 */
interface Node {
  type: string
  value?: string
  url?: string
  children?: Node[]
}

const FILE_URL_RE = /file:\/\/\/[^\s<>"'`|]+/gi

/** Drop punctuation that belongs to the sentence, and a closing bracket that was not opened. */
function trimEnd(url: string): string {
  for (;;) {
    const last = url[url.length - 1]
    if ('.,;:!?*'.includes(last)) url = url.slice(0, -1)
    else if (last === ')' && !url.includes('(')) url = url.slice(0, -1)
    else if (last === ']' && !url.includes('[')) url = url.slice(0, -1)
    else return url
  }
}

function linkify(value: string): Node[] | null {
  const out: Node[] = []
  let last = 0
  for (const m of value.matchAll(FILE_URL_RE)) {
    const url = trimEnd(m[0])
    if (url.length <= 'file:///'.length) continue
    if (m.index! > last) out.push({ type: 'text', value: value.slice(last, m.index) })
    out.push({ type: 'link', url, children: [{ type: 'text', value: url }] })
    last = m.index! + url.length
  }
  if (out.length === 0) return null
  if (last < value.length) out.push({ type: 'text', value: value.slice(last) })
  return out
}

function walk(node: Node): void {
  if (!node.children || node.type === 'link' || node.type === 'linkReference') return
  node.children = node.children.flatMap((child) => {
    if (child.type === 'text') return linkify(child.value ?? '') ?? [child]
    walk(child)
    return [child]
  })
}

export function remarkFileLinks() {
  return (tree: unknown) => walk(tree as Node)
}
