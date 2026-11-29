import { Columns2, Rows2, X } from 'lucide-react'
import { useEffect, useRef, useState, type ReactNode } from 'react'

/**
 * Split panes for Unified Chat: a tmux-style tree of panes, each showing one thread.
 *
 * The focused pane is the one the app's `activeThreadId` (and the URL) belongs to: picking a
 * thread in the shared list opens it there, and focusing another pane makes its thread the
 * active one. Below the `lg` breakpoint the chat stays a single view; the layout is kept for
 * wider screens. The layout is remembered per browser.
 */

type Leaf = { kind: 'leaf'; id: string; threadId: string | null }
type Split = { kind: 'split'; id: string; dir: 'row' | 'col'; ratio: number; a: PaneNode; b: PaneNode }
type PaneNode = Leaf | Split
type Layout = { root: PaneNode; focused: string }

const STORAGE_KEY = 'aod-chat-layout-v1'
const MIN_RATIO = 0.15
const WIDE_QUERY = '(min-width: 1024px)'

const newId = () => Math.random().toString(36).slice(2, 10)

function isNode(v: unknown): v is PaneNode {
  if (!v || typeof v !== 'object') return false
  const n = v as Record<string, unknown>
  if (typeof n.id !== 'string') return false
  if (n.kind === 'leaf') return n.threadId === null || typeof n.threadId === 'string'
  return (
    n.kind === 'split' &&
    (n.dir === 'row' || n.dir === 'col') &&
    typeof n.ratio === 'number' &&
    isNode(n.a) &&
    isNode(n.b)
  )
}

function leaves(node: PaneNode): Leaf[] {
  return node.kind === 'leaf' ? [node] : [...leaves(node.a), ...leaves(node.b)]
}

function findLeaf(node: PaneNode, id: string): Leaf | null {
  return leaves(node).find((l) => l.id === id) ?? null
}

function mapNode(node: PaneNode, id: string, fn: (n: PaneNode) => PaneNode): PaneNode {
  if (node.id === id) return fn(node)
  if (node.kind === 'leaf') return node
  return { ...node, a: mapNode(node.a, id, fn), b: mapNode(node.b, id, fn) }
}

/** The leaf's sibling: the node that takes the parent split's place when the leaf closes. */
function siblingOf(node: PaneNode, id: string): PaneNode | null {
  if (node.kind === 'leaf') return null
  if (node.a.id === id) return node.b
  if (node.b.id === id) return node.a
  return siblingOf(node.a, id) ?? siblingOf(node.b, id)
}

/** The tree without `id`; its sibling takes the parent split's place. */
function removeLeaf(node: PaneNode, id: string): PaneNode {
  if (node.kind === 'leaf') return node
  if (node.a.id === id) return node.b
  if (node.b.id === id) return node.a
  return { ...node, a: removeLeaf(node.a, id), b: removeLeaf(node.b, id) }
}

function readLayout(activeThreadId: string | null): Layout {
  try {
    const raw = JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? 'null') as Partial<Layout> | null
    if (raw && isNode(raw.root) && typeof raw.focused === 'string' && findLeaf(raw.root, raw.focused)) {
      return { root: raw.root, focused: raw.focused }
    }
  } catch {
    // unreadable or unavailable storage: start fresh
  }
  const id = newId()
  return { root: { kind: 'leaf', id, threadId: activeThreadId }, focused: id }
}

function useMediaQuery(query: string): boolean {
  const [matches, setMatches] = useState(() => window.matchMedia(query).matches)
  useEffect(() => {
    const mql = window.matchMedia(query)
    const onChange = () => setMatches(mql.matches)
    onChange()
    mql.addEventListener('change', onChange)
    return () => mql.removeEventListener('change', onChange)
  }, [query])
  return matches
}

export interface PaneRenderArgs {
  /** The pane's key: stable while the pane exists. */
  key: string
  threadId: string | null
  focused: boolean
  /** Split / close buttons for the pane's header. */
  controls: ReactNode
  /** A thread chosen from inside the pane (fork, linked thread, deleted thread -> null). */
  selectThread: (id: string | null, keepListOpen?: boolean) => void
}

const CONTROL_BTN =
  'grid size-8 place-items-center rounded-lg border border-slate-800 bg-slate-900 text-slate-400 hover:bg-slate-800 hover:text-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-cyan-500/60'

export function ChatSplitLayout({
  activeThreadId,
  knownThreadIds,
  onSelectThread,
  renderSingle,
  renderList,
  renderPane,
}: {
  activeThreadId: string | null
  /** Thread ids that exist (null while the list is still loading): panes drop vanished threads. */
  knownThreadIds: Set<string> | null
  onSelectThread: (id: string | null, keepListOpen?: boolean) => void
  /** The ordinary one-pane chat (thread list + conversation); `controls` offers to split it. */
  renderSingle: (controls: ReactNode) => ReactNode
  /** The shared thread list beside split panes. */
  renderList: () => ReactNode
  renderPane: (pane: PaneRenderArgs) => ReactNode
}) {
  const wide = useMediaQuery(WIDE_QUERY)
  const [layout, setLayout] = useState<Layout>(() => readLayout(activeThreadId))
  const layoutRef = useRef(layout)
  layoutRef.current = layout

  useEffect(() => {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(layout))
    } catch {
      // storage unavailable: the layout just isn't remembered
    }
  }, [layout])

  // The app's active thread belongs to the focused pane (list picks, Back/Forward, links
  // from other views all land here).
  useEffect(() => {
    setLayout((l) => {
      const leaf = findLeaf(l.root, l.focused)
      if (!leaf || leaf.threadId === activeThreadId) return l
      return { ...l, root: mapNode(l.root, leaf.id, () => ({ ...leaf, threadId: activeThreadId })) }
    })
  }, [activeThreadId])

  const threadOf = (leaf: Leaf): string | null => {
    const id = leaf.id === layout.focused ? activeThreadId : leaf.threadId
    return id && (knownThreadIds === null || knownThreadIds.has(id)) ? id : null
  }

  /** Focus a pane and make `threadId` the app's active thread (and URL). */
  const focusPane = (leafId: string, threadId: string | null, keepListOpen = false) => {
    setLayout((l) => ({
      focused: leafId,
      root: mapNode(l.root, leafId, (n) => ({ ...(n as Leaf), threadId })),
    }))
    onSelectThread(threadId, keepListOpen)
  }

  const split = (leafId: string, dir: 'row' | 'col') => {
    const l = layoutRef.current
    const leaf = findLeaf(l.root, leafId)
    if (!leaf) return
    const kept: Leaf = { ...leaf, threadId: threadOf(leaf) }
    const fresh: Leaf = { kind: 'leaf', id: newId(), threadId: null }
    setLayout({
      focused: fresh.id,
      root: mapNode(l.root, leafId, () => ({ kind: 'split', id: newId(), dir, ratio: 0.5, a: kept, b: fresh })),
    })
    onSelectThread(null, true) // the new pane waits for a pick from the list
  }

  const close = (leafId: string) => {
    const l = layoutRef.current
    const root = removeLeaf(l.root, leafId)
    if (root === l.root) return
    if (l.focused !== leafId) {
      setLayout({ ...l, root })
      return
    }
    // Focus moves into the neighbour that takes over the closed pane's space.
    const sibling = siblingOf(l.root, leafId)
    const next = (sibling ? leaves(sibling)[0] : null) ?? leaves(root)[0]
    setLayout({ root, focused: next.id })
    onSelectThread(next.threadId)
  }

  const setRatio = (splitId: string, ratio: number) => {
    const r = Math.min(1 - MIN_RATIO, Math.max(MIN_RATIO, ratio))
    setLayout((l) => ({ ...l, root: mapNode(l.root, splitId, (n) => ({ ...(n as Split), ratio: r })) }))
  }

  const controlsFor = (leafId: string, closable: boolean) => (
    <div className="flex items-center gap-1" role="group" aria-label="Pane layout">
      <button type="button" className={CONTROL_BTN} onClick={() => split(leafId, 'row')} title="Split right" aria-label="Split right">
        <Columns2 className="size-4" />
      </button>
      <button type="button" className={CONTROL_BTN} onClick={() => split(leafId, 'col')} title="Split down" aria-label="Split down">
        <Rows2 className="size-4" />
      </button>
      {closable && (
        <button type="button" className={CONTROL_BTN} onClick={() => close(leafId)} title="Close pane" aria-label="Close pane">
          <X className="size-4" />
        </button>
      )}
    </div>
  )

  if (!wide || layout.root.kind === 'leaf') {
    return <>{renderSingle(wide ? controlsFor(layout.focused, false) : null)}</>
  }

  const renderNode = (node: PaneNode): ReactNode => {
    if (node.kind === 'leaf') {
      const focused = node.id === layout.focused
      const threadId = threadOf(node)
      return (
        <div
          key={node.id}
          onPointerDownCapture={() => {
            if (!focused) focusPane(node.id, threadId)
          }}
          onFocusCapture={() => {
            if (!focused) focusPane(node.id, threadId)
          }}
          className={`flex min-h-0 min-w-0 flex-1 rounded-xl transition-shadow ${
            focused ? 'ring-1 ring-cyan-500/60' : 'ring-1 ring-transparent'
          }`}
        >
          {renderPane({
            key: node.id,
            threadId,
            focused,
            controls: controlsFor(node.id, true),
            selectThread: (id, keepListOpen) => focusPane(node.id, id, keepListOpen),
          })}
        </div>
      )
    }
    return <SplitBox key={node.id} node={node} onRatio={(r) => setRatio(node.id, r)} a={renderNode(node.a)} b={renderNode(node.b)} />
  }

  return (
    <div className="flex min-h-0 min-w-0 flex-1 gap-2">
      {renderList()}
      <div className="flex min-h-0 min-w-0 flex-1">{renderNode(layout.root)}</div>
    </div>
  )
}

function SplitBox({ node, onRatio, a, b }: { node: Split; onRatio: (r: number) => void; a: ReactNode; b: ReactNode }) {
  const boxRef = useRef<HTMLDivElement>(null)
  const row = node.dir === 'row'
  const ratioAt = (e: { clientX: number; clientY: number }) => {
    const rect = boxRef.current?.getBoundingClientRect()
    if (!rect) return node.ratio
    return row ? (e.clientX - rect.left) / rect.width : (e.clientY - rect.top) / rect.height
  }
  return (
    <div ref={boxRef} className={`flex min-h-0 min-w-0 flex-1 ${row ? 'flex-row' : 'flex-col'}`}>
      <div className="flex min-h-0 min-w-0" style={{ flex: `0 0 calc(${node.ratio * 100}% - 4px)` }}>
        {a}
      </div>
      <div
        role="separator"
        tabIndex={0}
        aria-orientation={row ? 'vertical' : 'horizontal'}
        aria-label={row ? 'Resize panes left and right' : 'Resize panes up and down'}
        aria-valuemin={MIN_RATIO * 100}
        aria-valuemax={(1 - MIN_RATIO) * 100}
        aria-valuenow={Math.round(node.ratio * 100)}
        title="Drag to resize · double-click to reset"
        onPointerDown={(e) => {
          e.preventDefault()
          e.currentTarget.setPointerCapture(e.pointerId)
        }}
        onPointerMove={(e) => {
          if (e.currentTarget.hasPointerCapture(e.pointerId)) onRatio(ratioAt(e))
        }}
        onDoubleClick={() => onRatio(0.5)}
        onKeyDown={(e) => {
          const step = e.shiftKey ? 0.1 : 0.03
          const less = row ? 'ArrowLeft' : 'ArrowUp'
          const more = row ? 'ArrowRight' : 'ArrowDown'
          if (e.key === less || e.key === more) {
            e.preventDefault()
            onRatio(node.ratio + (e.key === more ? step : -step))
          }
        }}
        className={`group relative flex shrink-0 touch-none items-center justify-center focus-visible:outline-none ${
          row ? 'w-2 cursor-col-resize' : 'h-2 cursor-row-resize'
        }`}
      >
        <span
          className={`rounded-full bg-slate-700 transition-colors group-hover:bg-cyan-500/70 group-focus-visible:bg-cyan-400 ${
            row ? 'h-10 w-1' : 'h-1 w-10'
          }`}
        />
      </div>
      <div className="flex min-h-0 min-w-0 flex-1">{b}</div>
    </div>
  )
}
