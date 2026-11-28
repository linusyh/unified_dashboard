import {
  Check,
  CheckCircle2,
  ClipboardCopy,
  Crosshair,
  FilePlus2,
  FolderKanban,
  MessageSquare,
  RefreshCw,
  RotateCcw,
  Send,
  Sparkles,
  Trash2,
  User,
  X,
} from 'lucide-react'
import { useState } from 'react'
import type { CommentSetDetail, CommentSetSummary, NavTab, UiComment } from '../types/api'

interface CommentsDrawerProps {
  open: boolean
  onClose: () => void
  activeTab: NavTab
  sets: CommentSetSummary[]
  activeSet: CommentSetDetail | null
  focusedCommentId: string | null
  onSwitchSet: (name: string) => Promise<void>
  onCreateSet: (name: string, description: string) => Promise<void>
  onDeleteSet: (name: string) => Promise<void>
  onRefresh: () => Promise<void>
  onFocusComment: (comment: UiComment) => void
  onToggleStatus: (comment: UiComment) => Promise<void>
  onDeleteComment: (commentId: string) => Promise<void>
  onReply: (commentId: string, body: string) => Promise<void>
}

function formatShortTime(ts: number): string {
  try {
    return new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  } catch {
    return ''
  }
}

export function CommentsDrawer({
  open,
  onClose,
  activeTab,
  sets,
  activeSet,
  focusedCommentId,
  onSwitchSet,
  onCreateSet,
  onDeleteSet,
  onRefresh,
  onFocusComment,
  onToggleStatus,
  onDeleteComment,
  onReply,
}: CommentsDrawerProps) {
  const [statusFilter, setStatusFilter] = useState<'open' | 'resolved' | 'all'>('open')
  const [tabOnly, setTabOnly] = useState(false)
  const [showNewSet, setShowNewSet] = useState(false)
  const [newSetName, setNewSetName] = useState('')
  const [newSetDesc, setNewSetDesc] = useState('')
  const [replyDrafts, setReplyDrafts] = useState<Record<string, string>>({})
  const [replyingId, setReplyingId] = useState<string | null>(null)
  const [copiedPrompt, setCopiedPrompt] = useState(false)
  const [error, setError] = useState<string | null>(null)

  if (!open) return null

  const comments = activeSet?.comments ?? []
  const filtered = comments
    .map((c, idx) => ({ comment: c, number: idx + 1 }))
    .filter(({ comment }) => {
      if (statusFilter !== 'all' && comment.status !== statusFilter) return false
      if (tabOnly && comment.tab !== activeTab) return false
      return true
    })

  const handleCreateSet = async () => {
    const clean = newSetName.trim().replace(/[^a-zA-Z0-9_-]/g, '-')
    if (!clean) return
    setError(null)
    try {
      await onCreateSet(clean, newSetDesc.trim())
      setNewSetName('')
      setNewSetDesc('')
      setShowNewSet(false)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
  }

  const handleSendReply = async (commentId: string) => {
    const text = (replyDrafts[commentId] ?? '').trim()
    if (!text) return
    setReplyingId(commentId)
    setError(null)
    try {
      await onReply(commentId, text)
      setReplyDrafts((prev) => ({ ...prev, [commentId]: '' }))
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setReplyingId(null)
    }
  }

  const copyForAgent = () => {
    if (!activeSet) return
    const openComments = activeSet.comments.filter((c) => c.status === 'open')
    const lines = [
      `Please review my UI comments in ${activeSet.file_path} (set: "${activeSet.name}", ${openComments.length} open):`,
      '',
      ...openComments.map(
        (c, i) =>
          `${i + 1}. [${c.tab}] <${c.element_tag}> "${c.element_label}" (${c.selector})\n   Comment (${c.id}): ${c.body}`,
      ),
      '',
      'After addressing or reviewing each item, reply via POST /api/comments/sets/' +
        `${activeSet.name}/items/<id>/replies (or update ${activeSet.file_path}) as "Gemini 4 Neon Agent (<Name>)".`,
    ]
    navigator.clipboard.writeText(lines.join('\n'))
    setCopiedPrompt(true)
    setTimeout(() => setCopiedPrompt(false), 1800)
  }

  return (
    <div
      data-comment-ui="true"
      className="fixed right-0 top-0 z-[68] flex h-[var(--dashboard-height,100dvh)] w-full flex-col bg-slate-950/98 border-l border-slate-800 shadow-2xl shadow-black/80 sm:w-[420px]"
    >
      {/* Header */}
      <div className="flex items-center justify-between px-4 py-3 border-b border-slate-800 bg-slate-900/80">
        <div className="flex items-center gap-2">
          <MessageSquare className="h-4 w-4 text-cyan-400" />
          <span className="text-sm font-semibold text-slate-100">UI Comments</span>
          <span className="rounded-full bg-slate-800 px-2 py-0.5 text-[11px] tabular-nums text-slate-300">
            {comments.filter((c) => c.status === 'open').length} open / {comments.length}
          </span>
        </div>
        <div className="flex items-center gap-1">
          <button
            onClick={() => onRefresh()}
            title="Refresh comments from disk"
            className="grid size-11 place-items-center rounded-md text-slate-400 hover:bg-slate-800 hover:text-slate-100 md:size-7"
          >
            <RefreshCw className="h-3.5 w-3.5" />
          </button>
          <button
            onClick={onClose}
            title="Close drawer"
            className="grid size-11 place-items-center rounded-md text-slate-400 hover:bg-slate-800 hover:text-slate-100 md:size-7"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
      </div>

      {/* File Switcher Bar */}
      <div className="p-3 border-b border-slate-800/80 bg-slate-900/40 space-y-2.5">
        <div className="flex items-center gap-1.5">
          <FolderKanban className="h-3.5 w-3.5 text-slate-400 shrink-0" />
          <select
            value={activeSet?.name ?? 'default'}
            onChange={(e) => onSwitchSet(e.target.value)}
            className="min-w-0 flex-1 rounded-lg bg-slate-950 border border-slate-800 px-2.5 py-1.5 text-base md:text-xs font-mono text-slate-100 focus:outline-none focus:border-cyan-500"
          >
            {sets.map((s) => (
              <option key={s.name} value={s.name}>
                {s.name}.json ({s.open_count}/{s.total_count})
              </option>
            ))}
          </select>
          <button
            onClick={() => setShowNewSet((v) => !v)}
            title="New comment set file"
            className="rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 p-1.5 text-cyan-300"
          >
            <FilePlus2 className="h-3.5 w-3.5" />
          </button>
          {activeSet && sets.length > 1 && (
            <button
              onClick={() => onDeleteSet(activeSet.name)}
              title={`Delete ${activeSet.name}.json`}
              className="rounded-lg bg-slate-900 hover:bg-rose-500/20 border border-slate-800 p-1.5 text-slate-400 hover:text-rose-300"
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          )}
        </div>

        {showNewSet && (
          <div className="rounded-lg bg-slate-950 border border-slate-800 p-2.5 space-y-2">
            <input
              value={newSetName}
              onChange={(e) => setNewSetName(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && handleCreateSet()}
              placeholder="New file name (e.g. phase2-polish)"
              className="w-full rounded-md bg-slate-900 border border-slate-800 px-2.5 py-1.5 text-xs font-mono text-slate-100 placeholder:text-slate-500 focus:outline-none focus:border-cyan-500"
            />
            <input
              value={newSetDesc}
              onChange={(e) => setNewSetDesc(e.target.value)}
              placeholder="Optional description..."
              className="w-full rounded-md bg-slate-900 border border-slate-800 px-2.5 py-1.5 text-xs text-slate-200 placeholder:text-slate-500 focus:outline-none focus:border-cyan-500"
            />
            <div className="flex justify-end gap-1.5">
              <button
                onClick={() => setShowNewSet(false)}
                className="px-2 py-1 text-xs text-slate-400 hover:text-slate-200"
              >
                Cancel
              </button>
              <button
                onClick={handleCreateSet}
                className="rounded-md bg-cyan-500 hover:bg-cyan-400 px-3 py-1 text-xs font-semibold text-slate-950"
              >
                Create &amp; Switch
              </button>
            </div>
          </div>
        )}

        <div className="flex items-center justify-between gap-2 text-[11px]">
          <span className="font-mono text-slate-500 truncate" title={activeSet?.file_path ?? ''}>
            .comments/{activeSet?.name ?? 'default'}.json
          </span>
          <button
            onClick={copyForAgent}
            className="inline-flex items-center gap-1 rounded-md bg-slate-800 hover:bg-slate-700 border border-slate-700 px-2 py-1 text-[11px] font-medium text-slate-200 shrink-0"
          >
            {copiedPrompt ? <Check className="h-3 w-3 text-emerald-400" /> : <ClipboardCopy className="h-3 w-3" />}
            {copiedPrompt ? 'Copied!' : 'Copy for Agent'}
          </button>
        </div>

        {/* Filters */}
        <div className="flex items-center justify-between gap-2">
          <div className="flex gap-1">
            {(['open', 'resolved', 'all'] as const).map((st) => (
              <button
                key={st}
                onClick={() => setStatusFilter(st)}
                className={`rounded-md px-2 py-1 text-[11px] capitalize ${
                  statusFilter === st
                    ? 'bg-cyan-500/15 text-cyan-200 border border-cyan-500/30 font-medium'
                    : 'text-slate-400 hover:text-slate-200 border border-transparent'
                }`}
              >
                {st}
              </button>
            ))}
          </div>
          <label className="inline-flex items-center gap-1.5 text-[11px] text-slate-400 cursor-pointer select-none">
            <input
              type="checkbox"
              checked={tabOnly}
              onChange={(e) => setTabOnly(e.target.checked)}
              className="rounded border-slate-700 bg-slate-900 accent-cyan-400"
            />
            Current tab ({activeTab})
          </label>
        </div>
      </div>

      {error && (
        <div className="mx-3 mt-2 rounded-lg bg-rose-500/10 border border-rose-500/30 px-3 py-2 text-xs text-rose-200">
          {error}
        </div>
      )}

      {/* Comment Thread Cards */}
      <div className="flex-1 overflow-y-auto p-3 space-y-3">
        {filtered.length === 0 ? (
          <div className="p-8 text-center text-xs text-slate-500 space-y-1.5">
            <MessageSquare className="h-7 w-7 mx-auto text-slate-700" />
            <div>No {statusFilter === 'all' ? '' : statusFilter} comments in this file.</div>
            <div>Turn on <strong>Comment Mode</strong> (`Alt+C`) and click any UI element to add one.</div>
          </div>
        ) : (
          filtered.map(({ comment: c, number }) => {
            const isFocused = c.id === focusedCommentId
            const resolved = c.status === 'resolved'
            return (
              <div
                key={c.id}
                className={`rounded-xl border p-3 space-y-2.5 transition-colors ${
                  isFocused
                    ? 'bg-cyan-500/10 border-cyan-500/50'
                    : resolved
                      ? 'bg-slate-900/40 border-slate-800/60 opacity-75'
                      : 'bg-slate-900/80 border-slate-800'
                }`}
              >
                {/* Anchor Header */}
                <div className="flex items-start justify-between gap-2">
                  <button
                    onClick={() => onFocusComment(c)}
                    className="flex items-start gap-2 min-w-0 text-left group"
                    title="Jump to tab & highlight element"
                  >
                    <span
                      className={`mt-0.5 flex h-5 min-w-5 items-center justify-center rounded-full px-1 text-[10px] font-bold shrink-0 ${
                        resolved ? 'bg-emerald-500/20 text-emerald-300' : 'bg-cyan-400 text-slate-950'
                      }`}
                    >
                      {number}
                    </span>
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5">
                        <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] uppercase font-medium text-slate-300">
                          {c.tab}
                        </span>
                        <span className="text-xs font-medium text-slate-100 group-hover:text-cyan-300 truncate">
                          {c.element_label}
                        </span>
                      </div>
                      <div className="text-[10px] font-mono text-slate-500 truncate mt-0.5">
                        &lt;{c.element_tag}&gt; {c.selector}
                      </div>
                    </div>
                  </button>

                  <div className="flex items-center gap-1 shrink-0">
                    <button
                      onClick={() => onFocusComment(c)}
                      title="Locate in UI"
                      className="rounded p-1 text-slate-400 hover:bg-slate-800 hover:text-cyan-300"
                    >
                      <Crosshair className="h-3.5 w-3.5" />
                    </button>
                    <button
                      onClick={() => onToggleStatus(c)}
                      title={resolved ? 'Reopen comment' : 'Resolve comment'}
                      className={`rounded p-1 ${
                        resolved
                          ? 'text-emerald-400 hover:bg-slate-800'
                          : 'text-slate-400 hover:bg-emerald-500/15 hover:text-emerald-300'
                      }`}
                    >
                      {resolved ? <RotateCcw className="h-3.5 w-3.5" /> : <CheckCircle2 className="h-3.5 w-3.5" />}
                    </button>
                    <button
                      onClick={() => onDeleteComment(c.id)}
                      title="Delete comment"
                      className="rounded p-1 text-slate-500 hover:bg-rose-500/15 hover:text-rose-300"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </div>

                {/* Root Comment Body */}
                <div className="rounded-lg bg-slate-950/70 border border-slate-800/70 px-3 py-2 text-xs text-slate-100 whitespace-pre-wrap leading-relaxed">
                  <div className="flex items-center justify-between text-[10px] text-slate-500 mb-1">
                    <span className="font-semibold text-slate-300">{c.author}</span>
                    <span>{formatShortTime(c.created_at)}</span>
                  </div>
                  {c.body}
                </div>

                {/* Replies Thread */}
                {c.replies.length > 0 && (
                  <div className="space-y-1.5 pl-3 border-l-2 border-slate-800">
                    {c.replies.map((r) => {
                      const isAgent = r.author_type === 'agent'
                      return (
                        <div
                          key={r.id}
                          className={`rounded-lg px-2.5 py-2 text-xs whitespace-pre-wrap leading-relaxed border ${
                            isAgent
                              ? 'bg-cyan-500/10 border-cyan-500/25 text-slate-100'
                              : 'bg-slate-950/60 border-slate-800/80 text-slate-200'
                          }`}
                        >
                          <div className="flex items-center justify-between gap-2 text-[10px] mb-1">
                            <span
                              className={`inline-flex items-center gap-1 font-semibold ${
                                isAgent ? 'text-cyan-300' : 'text-slate-300'
                              }`}
                            >
                              {isAgent ? <Sparkles className="h-3 w-3" /> : <User className="h-3 w-3" />}
                              {r.author}
                            </span>
                            <span className="text-slate-500">{formatShortTime(r.created_at)}</span>
                          </div>
                          {r.body}
                        </div>
                      )
                    })}
                  </div>
                )}

                {/* Inline Reply Input */}
                <div className="flex items-center gap-1.5">
                  <input
                    name="comment-thread-reply"
                    autoComplete="off"
                    data-1p-ignore="true"
                    data-lpignore="true"
                    data-form-type="other"
                    value={replyDrafts[c.id] ?? ''}
                    onChange={(e) => setReplyDrafts((prev) => ({ ...prev, [c.id]: e.target.value }))}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && !e.shiftKey) {
                        e.preventDefault()
                        handleSendReply(c.id)
                      }
                    }}
                    placeholder="Reply to thread..."
                    className="flex-1 rounded-lg bg-slate-950 border border-slate-800 px-2.5 py-1.5 text-xs text-slate-100 placeholder:text-slate-500 focus:outline-none focus:border-cyan-500"
                  />
                  <button
                    disabled={!(replyDrafts[c.id] ?? '').trim() || replyingId === c.id}
                    onClick={() => handleSendReply(c.id)}
                    className="rounded-lg bg-slate-800 hover:bg-cyan-500 hover:text-slate-950 p-1.5 text-slate-300 disabled:opacity-40 transition-colors"
                    title="Send reply"
                  >
                    <Send className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            )
          })
        )}
      </div>
    </div>
  )
}
