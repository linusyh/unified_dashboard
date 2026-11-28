import { Eye, EyeOff, MessageSquareCode, MessageSquarePlus, Send, X } from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'
import type { NavTab, UiComment } from '../types/api'
import {
  type DomTargetInfo,
  inspectDomTarget,
  isCommentUiElement,
  queryCommentElement,
  resolveMajorDomTarget,
} from '../utils/domCommentTarget'

interface CommentModeLayerProps {
  enabled: boolean
  onToggleMode: () => void
  showPins: boolean
  onTogglePins: () => void
  drawerOpen: boolean
  onToggleDrawer: () => void
  activeTab: NavTab
  activeSetName: string
  comments: UiComment[]
  focusedCommentId: string | null
  onCreateComment: (target: DomTargetInfo, body: string) => Promise<void>
  onClickPin: (comment: UiComment) => void
}

interface PinPosition {
  comment: UiComment
  index: number
  left: number
  top: number
}

export function CommentModeLayer({
  enabled,
  onToggleMode,
  showPins,
  onTogglePins,
  drawerOpen,
  onToggleDrawer,
  activeTab,
  activeSetName,
  comments,
  focusedCommentId,
  onCreateComment,
  onClickPin,
}: CommentModeLayerProps) {
  const [hovered, setHovered] = useState<DomTargetInfo | null>(null)
  const [selected, setSelected] = useState<DomTargetInfo | null>(null)
  const [draft, setDraft] = useState('')
  const [saving, setSaving] = useState(false)
  const [pins, setPins] = useState<PinPosition[]>([])
  const [flashRect, setFlashRect] = useState<{ x: number; y: number; width: number; height: number } | null>(null)

  const openCount = comments.filter((c) => c.status === 'open').length

  // Keyboard shortcuts: Alt+C toggles comment mode, Esc exits popover or mode
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.altKey && e.key.toLowerCase() === 'c') {
        e.preventDefault()
        onToggleMode()
      } else if (e.key === 'Escape') {
        if (selected) {
          setSelected(null)
          setDraft('')
        } else if (enabled) {
          onToggleMode()
        }
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [enabled, selected, onToggleMode])

  // Clear hover/selection when mode turns off
  useEffect(() => {
    if (!enabled) {
      setHovered(null)
      setSelected(null)
      setDraft('')
    }
  }, [enabled])

  // Capture hover & click across the page when Comment Mode is enabled
  useEffect(() => {
    if (!enabled) return

    const handleMove = (e: PointerEvent) => {
      if (selected) return
      if (isCommentUiElement(e.target)) {
        setHovered(null)
        return
      }
      const el = resolveMajorDomTarget(e.target)
      if (!el) {
        setHovered(null)
        return
      }
      setHovered(inspectDomTarget(el))
    }

    const handleClick = (e: MouseEvent) => {
      if (isCommentUiElement(e.target)) return
      e.preventDefault()
      e.stopPropagation()

      const el = resolveMajorDomTarget(e.target)
      if (!el) return
      const info = inspectDomTarget(el)
      setSelected(info)
      setHovered(null)
      setDraft('')
    }

    document.addEventListener('pointermove', handleMove, true)
    document.addEventListener('click', handleClick, true)
    return () => {
      document.removeEventListener('pointermove', handleMove, true)
      document.removeEventListener('click', handleClick, true)
    }
  }, [enabled, selected])

  // Recompute DOM pin positions for comments on the current tab
  const recomputePins = useCallback(() => {
    if (!enabled && !showPins) {
      setPins([])
      return
    }
    const next: PinPosition[] = []
    comments.forEach((c, idx) => {
      if (c.tab !== activeTab) return
      const el = queryCommentElement(c.selector)
      if (!el) return
      const r = el.getBoundingClientRect()
      if (r.width === 0 && r.height === 0) return
      if (r.bottom < 0 || r.top > window.innerHeight || r.right < 0 || r.left > window.innerWidth) return
      next.push({
        comment: c,
        index: idx + 1,
        left: Math.min(window.innerWidth - 28, Math.max(8, r.right - 14)),
        top: Math.min(window.innerHeight - 28, Math.max(8, r.top - 10)),
      })
    })
    setPins(next)
  }, [comments, activeTab, enabled, showPins])

  useEffect(() => {
    recomputePins()
    const timer = window.setInterval(recomputePins, 700)
    window.addEventListener('resize', recomputePins)
    window.addEventListener('scroll', recomputePins, true)
    return () => {
      window.clearInterval(timer)
      window.removeEventListener('resize', recomputePins)
      window.removeEventListener('scroll', recomputePins, true)
    }
  }, [recomputePins])

  // Flash highlight box when a comment is focused from the drawer
  useEffect(() => {
    if (!focusedCommentId) return
    const target = comments.find((c) => c.id === focusedCommentId)
    if (!target || target.tab !== activeTab) return

    const timer = window.setTimeout(() => {
      const el = queryCommentElement(target.selector)
      if (!el) return
      el.scrollIntoView({ behavior: 'smooth', block: 'center' })
      const r = el.getBoundingClientRect()
      setFlashRect({ x: r.left, y: r.top, width: r.width, height: r.height })
      window.setTimeout(() => setFlashRect(null), 1800)
    }, 120)

    return () => window.clearTimeout(timer)
  }, [focusedCommentId, comments, activeTab])

  const submitComment = async () => {
    if (!selected || !draft.trim() || saving) return
    setSaving(true)
    try {
      await onCreateComment(selected, draft.trim())
      setSelected(null)
      setDraft('')
    } finally {
      setSaving(false)
    }
  }

  // Clamp comment prompt popover nicely inside the viewport
  const popoverPos = selected
    ? {
        left: Math.min(Math.max(16, selected.rect.x), Math.max(16, window.innerWidth - 360)),
        top:
          selected.rect.y + selected.rect.height + 210 < window.innerHeight
            ? selected.rect.y + selected.rect.height + 10
            : Math.max(16, selected.rect.y - 210),
      }
    : null

  const activeBox = selected ?? hovered

  return (
    <>
      {/* Hover / Selection Highlight Box */}
      {enabled && activeBox && (
        <div
          data-comment-ui="true"
          className="fixed pointer-events-none z-[60] transition-all duration-75"
          style={{
            left: activeBox.rect.x - 2,
            top: activeBox.rect.y - 2,
            width: activeBox.rect.width + 4,
            height: activeBox.rect.height + 4,
          }}
        >
          <div
            className={`h-full w-full rounded-lg ${
              selected
                ? 'border-2 border-cyan-400 bg-cyan-400/15 shadow-[0_0_0_4px_rgba(34,211,238,0.18)]'
                : 'border-2 border-dashed border-cyan-400/90 bg-cyan-400/10'
            }`}
          />
          <div className="absolute -top-6 left-0 inline-flex items-center gap-1.5 rounded bg-cyan-500 px-2 py-0.5 text-[10px] font-mono font-semibold text-slate-950 shadow max-w-[280px] truncate">
            <span>&lt;{activeBox.tag}&gt;</span>
            <span className="truncate font-sans">{activeBox.label}</span>
          </div>
        </div>
      )}

      {/* Drawer Focus Pulse Box */}
      {flashRect && (
        <div
          data-comment-ui="true"
          className="fixed pointer-events-none z-[61] rounded-lg border-2 border-fuchsia-400 bg-fuchsia-400/15 animate-pulse"
          style={{
            left: flashRect.x - 3,
            top: flashRect.y - 3,
            width: flashRect.width + 6,
            height: flashRect.height + 6,
          }}
        />
      )}

      {/* Anchored Comment Pins */}
      {pins.map((p) => (
        <button
          key={p.comment.id}
          data-comment-ui="true"
          onClick={() => onClickPin(p.comment)}
          title={`${p.comment.element_label}: ${p.comment.body}`}
          style={{ left: p.left, top: p.top }}
          className={`fixed z-[55] flex h-6 min-w-6 items-center justify-center rounded-full px-1.5 text-[11px] font-bold shadow-lg border transition-transform hover:scale-110 ${
            p.comment.status === 'resolved'
              ? 'bg-emerald-500/90 text-slate-950 border-emerald-200'
              : 'bg-cyan-400 text-slate-950 border-white'
          }`}
        >
          {p.index}
        </button>
      ))}

      {/* Anchored New Comment Prompt Popover */}
      {enabled && selected && popoverPos && (
        <div
          data-comment-ui="true"
          style={{ left: popoverPos.left, top: popoverPos.top }}
          className="fixed z-[70] w-[340px] max-w-[calc(100vw-32px)] rounded-xl bg-slate-900 border border-cyan-500/50 shadow-2xl shadow-black/70 p-3.5 space-y-2.5"
        >
          <div className="flex items-start justify-between gap-2">
            <div className="min-w-0">
              <div className="flex items-center gap-1.5 text-xs font-semibold text-cyan-300">
                <MessageSquarePlus className="h-3.5 w-3.5 shrink-0" />
                <span className="truncate">{selected.label}</span>
              </div>
              <div className="text-[10px] font-mono text-slate-500 truncate mt-0.5">
                {activeSetName}.json · &lt;{selected.tag}&gt; · {selected.selector}
              </div>
            </div>
            <button
              onClick={() => {
                setSelected(null)
                setDraft('')
              }}
              className="rounded p-1 text-slate-400 hover:bg-slate-800 hover:text-slate-100"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>

          <textarea
            autoFocus
            rows={3}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
                e.preventDefault()
                submitComment()
              }
            }}
            placeholder="Leave feedback or instructions for the agent... (Ctrl/Cmd+Enter to save)"
            className="w-full resize-none rounded-lg bg-slate-950 border border-slate-800 px-3 py-2 text-xs text-slate-100 placeholder:text-slate-500 focus:outline-none focus:border-cyan-500"
          />

          <div className="flex items-center justify-between">
            <span className="text-[10px] text-slate-500">Tab: {activeTab}</span>
            <div className="flex items-center gap-1.5">
              <button
                onClick={() => {
                  setSelected(null)
                  setDraft('')
                }}
                className="rounded-md px-2.5 py-1 text-xs text-slate-400 hover:text-slate-200"
              >
                Cancel
              </button>
              <button
                disabled={!draft.trim() || saving}
                onClick={submitComment}
                className="inline-flex items-center gap-1 rounded-md bg-cyan-500 hover:bg-cyan-400 px-3 py-1 text-xs font-semibold text-slate-950 disabled:opacity-40"
              >
                <Send className="h-3 w-3" />
                {saving ? 'Saving...' : 'Add Comment'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Top Banner when Comment Mode is ON */}
      {enabled && (
        <div
          data-comment-ui="true"
          className="fixed top-3 left-1/2 -translate-x-1/2 z-[65] inline-flex items-center gap-2.5 rounded-full bg-cyan-500/95 text-slate-950 px-4 py-1.5 text-xs font-semibold shadow-xl shadow-cyan-950/50"
        >
          <MessageSquareCode className="h-3.5 w-3.5" />
          <span>Comment Mode ON · Click any UI block</span>
          <span className="rounded-full bg-slate-950/20 px-2 py-0.5 text-[10px] font-mono">
            {activeSetName}.json
          </span>
          <button
            onClick={onToggleMode}
            className="rounded-full bg-slate-950/15 hover:bg-slate-950/30 px-2 py-0.5 text-[10px]"
          >
            Esc
          </button>
        </div>
      )}

      {/* Floating Comment Control Dock (Bottom-Right) */}
      <div
        data-comment-ui="true"
        className="fixed bottom-4 right-4 z-[65] flex items-center gap-1.5 rounded-full bg-slate-900/95 border border-slate-700/90 p-1.5 shadow-xl shadow-black/60 backdrop-blur-sm"
      >
        <button
          onClick={onToggleMode}
          title="Toggle Comment Mode (Alt+C)"
          className={`inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 text-xs font-medium transition-colors ${
            enabled
              ? 'bg-cyan-400 text-slate-950 font-semibold'
              : 'text-slate-200 hover:bg-slate-800'
          }`}
        >
          <MessageSquarePlus className="h-3.5 w-3.5" />
          <span className="hidden sm:inline">{enabled ? 'Commenting' : 'Comment Mode'}</span>
        </button>

        <button
          onClick={onTogglePins}
          title={showPins ? 'Hide DOM pins' : 'Show DOM pins'}
          className={`rounded-full p-1.5 transition-colors ${
            showPins || enabled ? 'text-cyan-300 bg-cyan-500/15' : 'text-slate-400 hover:bg-slate-800 hover:text-slate-200'
          }`}
        >
          {showPins || enabled ? <Eye className="h-3.5 w-3.5" /> : <EyeOff className="h-3.5 w-3.5" />}
        </button>

        <button
          onClick={onToggleDrawer}
          title="Open Comments Drawer"
          className={`inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 text-xs font-medium transition-colors ${
            drawerOpen
              ? 'bg-slate-700 text-white'
              : 'bg-slate-800/90 text-slate-200 hover:bg-slate-700'
          }`}
        >
          <span className="font-mono text-[11px] max-w-[100px] truncate">{activeSetName}</span>
          <span
            className={`rounded-full px-1.5 py-0.5 text-[10px] font-bold tabular-nums ${
              openCount > 0 ? 'bg-cyan-400 text-slate-950' : 'bg-slate-700 text-slate-300'
            }`}
          >
            {openCount}
          </span>
        </button>
      </div>
    </>
  )
}
