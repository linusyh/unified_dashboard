import { ArrowDownLeft, ArrowUpRight, Check, ChevronDown, ChevronRight, Copy, Inbox, MailX, Network } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { api } from '../api/client'
import type { AgentMessage, ChatThread } from '../types/api'
import { copyText } from './CodeBlock'
import { HarnessIcon } from './HarnessIcon'
import { MarkdownMessage } from './MarkdownMessage'

// --------------------------------------------------------------------------- envelope

export interface AgentEnvelope {
  kind: 'message' | 'reply'
  id: string
  from: string
  fromThread: string
  hop: string
  inReplyTo?: string
  body: string
  note: string
}

const ENVELOPE_RE = /<agent_(message|reply)\s+([^>]*)>\n?([\s\S]*?)\n?<\/agent_\1>\s*(?:\[Agent Ops Dashboard\]\s*([\s\S]*?))?(?:<\/pasted_content>\s*)?$/

function attr(attrs: string, name: string): string {
  return attrs.match(new RegExp(`${name}="([^"]*)"`))?.[1] ?? ''
}

/** A turn delivered by agent-to-agent messaging (possibly wrapped by a TUI's paste marker). */
export function parseAgentEnvelope(content: string): AgentEnvelope | null {
  const start = content.indexOf('<agent_')
  if (start < 0 || start > 200) return null
  const m = content.slice(start).match(ENVELOPE_RE)
  if (!m) return null
  return {
    kind: m[1] as 'message' | 'reply',
    id: attr(m[2], 'id'),
    from: attr(m[2], 'from'),
    fromThread: attr(m[2], 'from_thread'),
    hop: attr(m[2], 'hop'),
    inReplyTo: attr(m[2], 'in_reply_to') || undefined,
    body: m[3].trim(),
    note: (m[4] ?? '').trim(),
  }
}

function harnessOf(label: string): string {
  return label.split(' · ')[0]?.trim() || 'unknown'
}

export function AgentEnvelopeView({
  envelope,
  onOpenThread,
}: {
  envelope: AgentEnvelope
  onOpenThread?: (threadId: string) => void
}) {
  const [open, setOpen] = useState(false)
  const [showNote, setShowNote] = useState(false)
  const harness = harnessOf(envelope.from)
  const title = envelope.from.split(' · ').slice(1).join(' · ')
  const canOpen = Boolean(onOpenThread && envelope.fromThread && envelope.fromThread !== 'unknown')
  const preview = envelope.body.replace(/\s+/g, ' ').trim()

  return (
    <div className="py-1.5" data-agent-envelope={envelope.kind}>
      <div className="flex items-center gap-2.5">
        <span className="h-px flex-1 bg-violet-500/25" />
        <div className="flex min-w-0 max-w-full items-center gap-1.5 rounded-full border border-violet-500/35 bg-violet-500/10 px-3 py-1 text-xs text-slate-200">
          <button
            type="button"
            onClick={() => setOpen((v) => !v)}
            aria-expanded={open}
            className="inline-flex min-w-0 items-center gap-1.5 text-left hover:text-white"
          >
            <ChevronRight className={`h-3.5 w-3.5 shrink-0 text-violet-300 transition-transform ${open ? 'rotate-90' : ''}`} />
            <Network className="h-3.5 w-3.5 shrink-0 text-violet-300" />
            <span className="shrink-0 font-medium text-violet-200">
              {envelope.kind === 'reply' ? 'Agent reply' : 'Agent message'}
            </span>
          </button>
          <span className="shrink-0 text-slate-500">from</span>
          <button
            type="button"
            disabled={!canOpen}
            onClick={() => canOpen && onOpenThread?.(envelope.fromThread)}
            className="inline-flex min-w-0 shrink-0 items-center gap-1 rounded px-1 py-0.5 text-slate-200 enabled:hover:bg-violet-500/20 enabled:hover:text-white disabled:cursor-default"
            title={canOpen ? `Open thread ${envelope.fromThread}` : undefined}
          >
            <HarnessIcon harness={harness} className="h-3 w-3 shrink-0" />
            <span className="truncate max-w-[12rem]">{title || harness}</span>
          </button>
          {envelope.hop && <span className="shrink-0 font-mono text-[10px] text-slate-400">hop {envelope.hop}</span>}
          {!open && preview && (
            <button
              type="button"
              onClick={() => setOpen(true)}
              className="hidden sm:inline min-w-0 max-w-[18rem] truncate text-[11px] text-slate-400 hover:text-slate-200"
              title="Expand agent message"
            >
              — {preview}
            </button>
          )}
        </div>
        <span className="h-px flex-1 bg-violet-500/25" />
      </div>

      {open && (
        <div className="mt-2 rounded-xl border border-dashed border-violet-500/35 bg-violet-950/15 px-4 py-3 text-slate-100 space-y-2">
          <div className="text-sm">
            <MarkdownMessage content={envelope.body} streaming={false} />
          </div>
          {envelope.note && (
            <div>
              <button
                type="button"
                onClick={() => setShowNote((v) => !v)}
                className="inline-flex items-center gap-1 text-[11px] text-slate-400 hover:text-slate-200"
                aria-expanded={showNote}
              >
                <ChevronDown className={`h-3 w-3 transition-transform ${showNote ? 'rotate-180' : ''}`} />
                Instructions the agent received
              </button>
              {showNote && (
                <p className="mt-1.5 text-[11px] leading-relaxed text-slate-400 whitespace-pre-wrap">{envelope.note}</p>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

// --------------------------------------------------------------------------- inbox toggle + log

const STATUS_STYLE: Record<string, string> = {
  queued: 'text-amber-300',
  delivering: 'text-cyan-300',
  answered: 'text-emerald-300',
  failed: 'text-rose-300',
  rejected: 'text-slate-400',
}

function ago(ts: number): string {
  const s = Math.max(0, Date.now() / 1000 - ts)
  if (s < 60) return 'just now'
  if (s < 3600) return `${Math.floor(s / 60)} min ago`
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`
  return `${Math.floor(s / 86400)} d ago`
}

/** A small button that copies `text` and briefly shows a check mark. */
function CopyButton({ text, label, title }: { text: string; label: string; title: string }) {
  const [copied, setCopied] = useState(false)
  return (
    <button
      type="button"
      title={title}
      onClick={async () => {
        if (await copyText(text)) {
          setCopied(true)
          window.setTimeout(() => setCopied(false), 1500)
        }
      }}
      className="inline-flex items-center gap-1 rounded-md border border-slate-700 px-2 py-1 text-[11px] text-slate-300 hover:border-slate-500 hover:text-white"
    >
      {copied ? <Check className="h-3 w-3 text-emerald-300" /> : <Copy className="h-3 w-3" />}
      {copied ? 'Copied' : label}
    </button>
  )
}

export function AgentInboxButton({
  thread,
  refreshKey,
  className,
  onThreadChange,
  onOpenThread,
  threadTitle,
}: {
  thread: ChatThread
  /** Resolves a thread id to a display title for the log. */
  threadTitle?: (threadId: string) => string | undefined
  /** Bump to reload the log (e.g. on an `agent_message` WebSocket event). */
  refreshKey: number
  className: string
  onThreadChange: (t: ChatThread) => void
  onOpenThread?: (threadId: string) => void
}) {
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [messages, setMessages] = useState<AgentMessage[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const rootRef = useRef<HTMLDivElement>(null)
  const accepting = Boolean(thread.accept_agent_messages)

  useEffect(() => {
    if (!open) return
    let cancelled = false
    api
      .agentMessages(thread.id)
      .then((res) => !cancelled && setMessages(res.messages))
      .catch((err) => !cancelled && setError(err instanceof Error ? err.message : String(err)))
    return () => {
      cancelled = true
    }
  }, [open, thread.id, refreshKey])

  useEffect(() => {
    if (!open) return
    const onDown = (e: PointerEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false)
    document.addEventListener('pointerdown', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('pointerdown', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  const toggleAccept = async () => {
    setBusy(true)
    setError(null)
    try {
      const res = await api.updateChatThread(thread.id, { accept_agent_messages: !accepting })
      onThreadChange(res.thread)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }

  const pending = (messages ?? []).filter((m) => m.to_thread_id === thread.id && m.status === 'queued').length

  return (
    <div ref={rootRef} className="relative">
      <button
        onClick={() => setOpen((v) => !v)}
        className={className}
        aria-expanded={open}
        aria-haspopup="dialog"
        title={accepting ? 'Agent inbox: other agents can message this thread' : 'Agent inbox: closed to other agents'}
      >
        {accepting ? (
          <Inbox className="h-3.5 w-3.5 text-violet-300" />
        ) : (
          <MailX className="h-3.5 w-3.5 text-slate-500" />
        )}
        <span className="sm:max-md:hidden">{accepting ? 'Inbox on' : 'Inbox off'}</span>
        {pending > 0 && (
          <span className="rounded-full bg-amber-400 px-1 text-[10px] font-semibold tabular-nums text-slate-950">{pending}</span>
        )}
      </button>
      {open && (
        <div
          role="dialog"
          aria-label="Agent messages"
          className="fixed inset-x-3 top-24 z-40 max-h-[70dvh] overflow-y-auto rounded-xl border border-slate-700 bg-slate-900 p-3 shadow-2xl sm:absolute sm:inset-x-auto sm:right-0 sm:top-full sm:mt-1.5 sm:max-h-none sm:w-[26rem] sm:overflow-visible"
        >
          <label className="flex cursor-pointer items-start gap-2.5">
            <input
              type="checkbox"
              checked={accepting}
              disabled={busy}
              onChange={toggleAccept}
              className="mt-0.5 h-4 w-4 accent-violet-500"
            />
            <span className="text-xs leading-relaxed text-slate-300">
              <span className="font-semibold text-slate-100">Accept agent messages</span>
              <br />
              Other agents (Claude, Codex, OpenCode, Antigravity, Hermes) can send this thread a message with{' '}
              <code className="text-violet-300">shared-brain send {thread.id}</code>. It is delivered as a new turn once
              this agent is idle, never mid-turn.
            </span>
          </label>
          <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
            <span className="text-[11px] text-slate-500">Thread ID</span>
            <code className="select-all rounded bg-slate-950 px-1.5 py-0.5 font-mono text-[11px] text-slate-200">{thread.id}</code>
            <CopyButton text={thread.id} label="Copy ID" title="Copy this thread's ID" />
            <CopyButton
              text={`shared-brain send ${thread.id} ""`}
              label="Copy send command"
              title="Copy a shared-brain command that messages this thread"
            />
          </div>
          {error && <p className="mt-2 text-xs text-rose-300">{error}</p>}
          <div className="mt-3 border-t border-slate-800 pt-2">
            <p className="mb-1.5 text-[11px] font-semibold uppercase tracking-wide text-slate-500">Recent agent messages</p>
            {messages === null ? (
              <p className="text-xs text-slate-500">Loading…</p>
            ) : messages.length === 0 ? (
              <p className="text-xs text-slate-500">None yet.</p>
            ) : (
              <ul className="max-h-72 space-y-1.5 overflow-y-auto pr-1">
                {messages.map((m) => {
                  const incoming = m.to_thread_id === thread.id
                  const other = incoming ? m.from_thread_id : m.to_thread_id
                  return (
                    <li key={m.id} className="rounded-lg border border-slate-800 bg-slate-950/60 px-2.5 py-1.5 text-xs">
                      <div className="flex items-center gap-1.5 text-[11px]">
                        {incoming ? (
                          <ArrowDownLeft className="h-3 w-3 text-violet-300" />
                        ) : (
                          <ArrowUpRight className="h-3 w-3 text-cyan-300" />
                        )}
                        <span className="text-slate-400">{incoming ? 'from' : 'to'}</span>
                        <button
                          type="button"
                          disabled={!other || !onOpenThread}
                          onClick={() => other && onOpenThread?.(other)}
                          className="truncate text-slate-200 enabled:hover:underline"
                        >
                          {incoming
                            ? m.from_label || 'unknown agent'
                            : (other && threadTitle?.(other)) || other}
                        </button>
                        <span className={`ml-auto shrink-0 ${STATUS_STYLE[m.status] ?? 'text-slate-400'}`}>{m.status}</span>
                        <span className="shrink-0 text-slate-500">{ago(m.created_at)}</span>
                      </div>
                      <p className="mt-0.5 line-clamp-2 text-slate-300">{m.body}</p>
                      {m.reply_text && (
                        <p className="mt-0.5 line-clamp-2 text-slate-500">
                          <span className="text-emerald-400/80">↳ </span>
                          {m.reply_text}
                        </p>
                      )}
                      {m.error && <p className="mt-0.5 text-rose-300/80">{m.error}</p>}
                    </li>
                  )
                })}
              </ul>
            )}
          </div>
        </div>
      )}
    </div>
  )
}
