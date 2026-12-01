/**
 * User messages can carry context the dashboard injected when they were sent: a
 * `<shared_context_handoff>` block (expanded `@ref`s and attached thread briefs) and, on a fork's
 * first turn, `<forked_conversation_history>`. The agent needs that text; the person reading the
 * chat does not. A resync from the native transcript brings it back into the stored message, so
 * it is folded away at display time, leaving the `@ref(...)` tokens to show as links.
 */

export interface MessageRef {
  threadId: string
  msgId: string | null
  mode: 'message' | 'context'
  /** From the handoff block, when the message still has it. */
  title?: string
  harness?: string
}

export type UserSegment =
  | { kind: 'text'; text: string }
  | { kind: 'ref'; ref: MessageRef }
  | { kind: 'image'; path: string }

const BLOCK_RE = /<(shared_context_handoff|forked_conversation_history)>[\s\S]*?<\/\1>\s*/g
const REF_RE =
  /@ref\(\s*thread=([a-zA-Z0-9_-]+)\s*,\s*msg=([a-zA-Z0-9_-]+)(?:\s*,\s*mode=(message|context))?\s*\)/g
// "### Referenced Message (`claude` · thread `id` · msg `mid` · …)\n- **Thread**: Title"
const REF_HEADER_RE =
  /### Referenced Message \(`([^`]+)` · thread `([^`]+)` · msg `([^`]+)`[^\n]*\n- \*\*Thread\*\*: ([^\n]*)/g
// "### Cross-Harness Context Brief (`claude` · `id`)\n- **Title**: Title"
const BRIEF_HEADER_RE = /### Cross-Harness Context Brief \(`([^`]+)` · `([^`]+)`\)(?:\n- \*\*Title\*\*: ([^\n]*))?/g
// Claude Code's TUI records a large paste inside these tags; the tags are not part of what was typed.
const PASTE_TAG_RE = /<\/?pasted_content(?: id="[^"]*")?>\n?/g

// Written by the backend for an attached image (app/services/chat_images.py).
const IMAGE_TOKEN_RE = /\s*\[Attached image: (\/[^\]\n]+)\]/g

export function splitUserMessage(content: string): UserSegment[] | null {
  content = content.replace(PASTE_TAG_RE, '')
  const blocks = content.match(BLOCK_RE)
  REF_RE.lastIndex = 0
  IMAGE_TOKEN_RE.lastIndex = 0
  if (!blocks && !REF_RE.test(content) && !IMAGE_TOKEN_RE.test(content)) return null

  const titles = new Map<string, { title: string; harness: string }>()
  const briefs: MessageRef[] = []
  for (const block of blocks ?? []) {
    if (!block.startsWith('<shared_context_handoff>')) continue
    for (const m of block.matchAll(REF_HEADER_RE)) {
      titles.set(`${m[2]}:${m[3]}`, { harness: m[1], title: m[4].trim() })
      titles.set(m[2], { harness: m[1], title: m[4].trim() })
    }
    for (const m of block.matchAll(BRIEF_HEADER_RE)) {
      briefs.push({ threadId: m[2], msgId: null, mode: 'context', harness: m[1], title: m[3]?.trim() })
    }
  }

  const images: UserSegment[] = []
  const text = content.replace(BLOCK_RE, '').replace(IMAGE_TOKEN_RE, (_m, path: string) => {
    images.push({ kind: 'image', path })
    return ''
  })
  const segments: UserSegment[] = []
  const linked = new Set<string>()
  let last = 0
  for (const m of text.matchAll(REF_RE)) {
    if (m.index! > last) segments.push({ kind: 'text', text: text.slice(last, m.index) })
    const known = titles.get(`${m[1]}:${m[2]}`)
    segments.push({
      kind: 'ref',
      ref: { threadId: m[1], msgId: m[2], mode: (m[3] as MessageRef['mode']) ?? 'message', ...known },
    })
    linked.add(m[1])
    last = m.index! + m[0].length
  }
  if (last < text.length) segments.push({ kind: 'text', text: text.slice(last) })

  // Threads attached as a whole (dragged in) have no @ref token in the prompt: lead with them.
  const attached = briefs
    .filter((b, i) => !linked.has(b.threadId) && briefs.findIndex((x) => x.threadId === b.threadId) === i)
    .map((b) => ({ kind: 'ref' as const, ref: { ...b, title: b.title || titles.get(b.threadId)?.title } }))
  if (attached.length) {
    const first = segments[0]
    if (first?.kind === 'text') first.text = first.text.replace(/^\s+/, '')
    segments.unshift(...attached, { kind: 'text', text: '\n' })
  }
  if (segments[0]?.kind === 'text') segments[0].text = segments[0].text.replace(/^\s+/, '')
  return [...segments, ...images]
}
