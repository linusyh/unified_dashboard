import {
  AlertTriangle,
  CheckCircle2,
  History,
  Loader2,
  Search,
  ShieldAlert,
  ShieldCheck,
  ShieldX,
  Terminal,
  X,
  Zap,
} from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { api, errorText } from '../api/client'
import type { ChatEngine, EngineCapabilities, NativeSessionInfo, PendingPermission } from '../types/api'

/** A permission prompt as the chat UI tracks it: pending, being answered, or resolved. */
export interface PermissionCardState extends PendingPermission {
  /** The decision the server confirmed (`permission_resolved`), or 'expired' when the turn ended first. */
  decision?: string | null
  /** The decision this client sent and is waiting on. */
  sending?: string | null
}

const OPTION_LABEL: Record<string, string> = {
  allow_once: 'Allow once',
  allow_always: 'Always allow',
  deny: 'Deny',
  external: 'Answered in terminal',
}

function optionLabel(opt: string): string {
  return OPTION_LABEL[opt] ?? opt.replace(/_/g, ' ').replace(/^\w/, (c) => c.toUpperCase())
}

function optionClass(opt: string): string {
  if (opt === 'deny') return 'bg-rose-500/15 hover:bg-rose-500/25 border-rose-500/40 text-rose-200 focus-visible:ring-rose-400'
  if (opt === 'allow_always')
    return 'bg-slate-900 hover:bg-slate-800 border-slate-700 text-slate-200 focus-visible:ring-cyan-400'
  return 'bg-cyan-500/20 hover:bg-cyan-500/30 border-cyan-500/40 text-cyan-100 focus-visible:ring-cyan-400'
}

export function PermissionCard({
  card,
  canAnswer,
  onDecide,
}: {
  card: PermissionCardState
  canAnswer: boolean
  onDecide: (requestId: string, decision: string) => void
}) {
  const pending = !card.decision
  const firstBtnRef = useRef<HTMLButtonElement | null>(null)

  useEffect(() => {
    // Pull keyboard focus to a newly pending prompt so it can be answered without the mouse.
    if (pending && canAnswer && !card.sending) firstBtnRef.current?.focus({ preventScroll: true })
  }, [card.request_id])

  const onKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (!pending || !canAnswer || card.sending) return
    const idx = Number.parseInt(e.key, 10)
    if (idx >= 1 && idx <= card.options.length) {
      e.preventDefault()
      onDecide(card.request_id, card.options[idx - 1])
      return
    }
    if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
      const btns = Array.from(e.currentTarget.querySelectorAll<HTMLButtonElement>('button[data-perm-opt]'))
      const cur = btns.indexOf(document.activeElement as HTMLButtonElement)
      if (btns.length === 0) return
      e.preventDefault()
      const next = e.key === 'ArrowRight' ? (cur + 1) % btns.length : (cur - 1 + btns.length) % btns.length
      btns[next]?.focus()
    }
  }

  const resolvedIcon =
    card.decision === 'deny' ? (
      <ShieldX className="h-3.5 w-3.5 text-rose-400 shrink-0" />
    ) : card.decision === 'expired' ? (
      <ShieldAlert className="h-3.5 w-3.5 text-slate-500 shrink-0" />
    ) : (
      <ShieldCheck className="h-3.5 w-3.5 text-emerald-400 shrink-0" />
    )

  return (
    <div
      role="group"
      aria-label={`Permission request: ${card.tool}`}
      onKeyDown={onKeyDown}
      className={`rounded-lg border text-xs overflow-hidden ${
        pending ? 'bg-amber-500/[0.07] border-amber-500/40' : 'bg-slate-950/70 border-slate-800/90'
      }`}
    >
      <div className="flex items-start gap-2 px-3 py-2">
        {pending ? <ShieldAlert className="h-3.5 w-3.5 text-amber-300 shrink-0 mt-0.5" /> : <span className="mt-0.5">{resolvedIcon}</span>}
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
            <span className={`font-semibold ${pending ? 'text-amber-200' : 'text-slate-300'}`}>
              {pending ? 'Permission needed' : 'Permission'}
            </span>
            <span className="rounded bg-slate-900 border border-slate-800 px-1.5 py-0.5 font-mono text-[10px] text-cyan-300">
              {card.tool}
            </span>
            {!pending && (
              <span className="text-[11px] text-slate-400">
                {card.decision === 'expired' ? 'No longer pending' : optionLabel(card.decision ?? '')}
              </span>
            )}
          </div>
          {card.summary && (
            <pre className="mt-1 font-mono text-[11px] text-slate-300 whitespace-pre-wrap break-all max-h-40 overflow-y-auto">
              {card.summary}
            </pre>
          )}
        </div>
      </div>
      {pending && (
        <div className="flex flex-wrap items-center gap-1.5 px-3 pb-2.5">
          {card.options.map((opt, i) => (
            <button
              key={opt}
              ref={i === 0 ? firstBtnRef : undefined}
              data-perm-opt
              disabled={!canAnswer || Boolean(card.sending)}
              onClick={() => onDecide(card.request_id, opt)}
              title={`${optionLabel(opt)} (press ${i + 1})`}
              className={`inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-[11px] font-medium transition-colors focus:outline-none focus-visible:ring-2 disabled:opacity-50 disabled:cursor-not-allowed ${optionClass(opt)}`}
            >
              {card.sending === opt && <Loader2 className="h-3 w-3 animate-spin" />}
              {optionLabel(opt)}
              <kbd className="hidden sm:inline text-[9px] font-mono opacity-60">{i + 1}</kbd>
            </button>
          ))}
          {!canAnswer && <span className="text-[10px] text-slate-500">Reconnecting...</span>}
        </div>
      )}
    </div>
  )
}

/** Compact Legacy / Live segmented control. Switching to Live needs an engine for the harness. */
export function EngineToggle({
  value,
  liveAvailable,
  disabled,
  disabledReason,
  onChange,
  size = 'sm',
}: {
  value: ChatEngine
  liveAvailable: boolean
  disabled?: boolean
  disabledReason?: string
  onChange: (next: ChatEngine) => void
  size?: 'sm' | 'xs'
}) {
  const pad = size === 'xs' ? 'px-1.5 py-0.5 text-[10px]' : 'px-2 py-1 text-[11px]'
  const opts: { id: ChatEngine; label: string; enabled: boolean; title: string }[] = [
    {
      id: 'legacy',
      label: 'Legacy',
      enabled: !disabled,
      title: 'Legacy runner: one headless CLI process per turn',
    },
    {
      id: 'live',
      label: 'Live',
      enabled: !disabled && liveAvailable,
      title: liveAvailable
        ? 'Live engine: the harness CLI is the single writer for this session (permission prompts, resumable)'
        : 'No live engine for this harness yet',
    },
  ]
  return (
    <div
      role="radiogroup"
      aria-label="Chat engine"
      title={disabled ? disabledReason : undefined}
      className="inline-flex items-center rounded-md bg-slate-950 border border-slate-800 p-0.5"
    >
      {opts.map((o) => {
        const selected = value === o.id
        return (
          <button
            key={o.id}
            type="button"
            role="radio"
            aria-checked={selected}
            disabled={!o.enabled && !selected}
            onClick={() => !selected && o.enabled && onChange(o.id)}
            title={disabled && disabledReason ? disabledReason : o.title}
            className={`inline-flex items-center gap-1 rounded ${pad} font-medium transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400 disabled:cursor-not-allowed ${
              selected
                ? o.id === 'live'
                  ? 'bg-emerald-500/20 text-emerald-200'
                  : 'bg-slate-800 text-slate-100'
                : 'text-slate-400 hover:text-slate-200 disabled:opacity-40 disabled:hover:text-slate-400'
            }`}
          >
            {o.id === 'live' && <Zap className="h-2.5 w-2.5" />}
            {o.label}
          </button>
        )
      })}
    </div>
  )
}

export function LiveBadge({ title = 'Live engine thread' }: { title?: string }) {
  return (
    <span
      title={title}
      className="inline-flex items-center gap-0.5 rounded bg-emerald-500/10 border border-emerald-500/30 px-1 py-0.5 text-[9px] font-semibold uppercase text-emerald-300"
    >
      <Zap className="h-2.5 w-2.5" />
      Live
    </span>
  )
}

export function relativeTime(unixSeconds: number | null | undefined): string {
  if (!unixSeconds) return ''
  const diff = Date.now() / 1000 - unixSeconds
  if (diff < 45) return 'just now'
  const mins = Math.round(diff / 60)
  if (mins < 60) return `${mins}m ago`
  const hours = Math.round(diff / 3600)
  if (hours < 24) return `${hours}h ago`
  const days = Math.round(diff / 86400)
  if (days < 30) return `${days}d ago`
  return new Date(unixSeconds * 1000).toLocaleDateString()
}

export function ResumeSessionPicker({
  engines,
  harnessLabel,
  harnessBadge,
  defaultWorkspace,
  onClose,
  onOpenThread,
  onAdopted,
}: {
  engines: Record<string, EngineCapabilities>
  harnessLabel: (id: string) => string
  harnessBadge: (id: string) => string
  defaultWorkspace?: string
  onClose: () => void
  onOpenThread: (threadId: string) => void
  onAdopted: (threadId: string) => Promise<void>
}) {
  const harnessIds = useMemo(
    () => Object.entries(engines).filter(([, caps]) => caps.list_sessions).map(([id]) => id),
    [engines],
  )
  const [harness, setHarness] = useState<string>('all')
  const [query, setQuery] = useState('')
  const [sessions, setSessions] = useState<NativeSessionInfo[]>([])
  const [errors, setErrors] = useState<Record<string, string>>({})
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [busyKey, setBusyKey] = useState<string | null>(null)
  const searchRef = useRef<HTMLInputElement | null>(null)

  useEffect(() => {
    searchRef.current?.focus()
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [onClose])

  useEffect(() => {
    if (harnessIds.length === 0) return
    let cancelled = false
    setLoading(true)
    setLoadError(null)
    api
      .nativeSessions({ harness_id: harness === 'all' ? undefined : harness, limit: 200 })
      .then((res) => {
        if (cancelled) return
        setSessions(res.sessions ?? [])
        setErrors(res.errors ?? {})
      })
      .catch((err) => {
        if (!cancelled) setLoadError(errorText(err))
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [harness, harnessIds.length])

  const q = query.trim().toLowerCase()
  const visible = q
    ? sessions.filter((s) =>
        [s.title, s.workspace ?? '', s.provider_session_id].some((v) => v.toLowerCase().includes(q)),
      )
    : sessions

  const choose = async (s: NativeSessionInfo) => {
    if (s.thread_id) {
      onOpenThread(s.thread_id)
      onClose()
      return
    }
    const key = `${s.harness_id}:${s.provider_session_id}`
    setBusyKey(key)
    setLoadError(null)
    try {
      const res = await api.adoptNativeSession({
        harness_id: s.harness_id,
        provider_session_id: s.provider_session_id,
        workspace_path: s.workspace || defaultWorkspace || undefined,
        title: s.title || undefined,
      })
      await onAdopted(res.thread.id)
      onClose()
    } catch (err) {
      setLoadError(errorText(err))
    } finally {
      setBusyKey(null)
    }
  }

  const errorEntries = Object.entries(errors)

  return (
    <div className="fixed inset-0 z-50 flex items-start justify-center p-4 pt-[10vh]">
      <div className="fixed inset-0 bg-black/70" onClick={onClose} />
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Resume a harness session"
        className="relative z-10 w-full max-w-2xl max-h-[75vh] flex flex-col rounded-xl bg-slate-950 border border-slate-700 shadow-2xl overflow-hidden"
      >
        <div className="flex items-center justify-between gap-2 px-4 py-3 border-b border-slate-800/80 bg-slate-900/70">
          <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
            <History className="h-4 w-4 text-cyan-400" />
            Resume session
          </div>
          <button
            onClick={onClose}
            aria-label="Close"
            className="rounded p-1 text-slate-400 hover:bg-slate-800 hover:text-slate-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {harnessIds.length === 0 ? (
          <div className="p-6 text-center text-xs text-slate-400">
            No harness has a live engine yet, so there are no native sessions to resume.
          </div>
        ) : (
          <>
            <div className="px-4 py-2.5 border-b border-slate-800/80 space-y-2">
              <div className="flex gap-1 overflow-x-auto">
                {['all', ...harnessIds].map((f) => (
                  <button
                    key={f}
                    onClick={() => setHarness(f)}
                    className={`rounded-md px-2 py-1 text-[11px] capitalize shrink-0 transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400 ${
                      harness === f ? 'bg-slate-800 text-slate-100 font-medium' : 'text-slate-400 hover:text-slate-200'
                    }`}
                  >
                    {f === 'all' ? 'All' : harnessLabel(f)}
                  </button>
                ))}
              </div>
              <label className="flex items-center gap-2 rounded-md bg-slate-900 border border-slate-800 px-2 py-1.5 focus-within:border-cyan-500">
                <Search className="h-3.5 w-3.5 text-slate-500 shrink-0" />
                <input
                  ref={searchRef}
                  name="resume-session-search"
                  autoComplete="off"
                  data-1p-ignore="true"
                  data-lpignore="true"
                  data-form-type="other"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="Search title, workspace, or session id"
                  className="w-full bg-transparent text-xs text-slate-200 placeholder:text-slate-600 focus:outline-none"
                />
              </label>
              {errorEntries.length > 0 && (
                <div className="space-y-0.5">
                  {errorEntries.map(([hid, msg]) => (
                    <div key={hid} className="flex items-start gap-1.5 text-[10px] text-amber-300/80" title={msg}>
                      <AlertTriangle className="h-3 w-3 shrink-0 mt-px" />
                      <span className="truncate">
                        {harnessLabel(hid)}: {msg}
                      </span>
                    </div>
                  ))}
                </div>
              )}
              {loadError && (
                <div className="rounded-md bg-rose-500/10 border border-rose-500/30 px-2.5 py-1.5 text-[11px] text-rose-200">
                  {loadError}
                </div>
              )}
            </div>

            <div className="flex-1 overflow-y-auto p-2 space-y-1">
              {loading && sessions.length === 0 ? (
                <div className="flex items-center justify-center gap-2 p-6 text-xs text-slate-400">
                  <Loader2 className="h-4 w-4 animate-spin text-cyan-400" />
                  Loading sessions...
                </div>
              ) : visible.length === 0 ? (
                <div className="p-6 text-center text-xs text-slate-500">
                  {q ? 'No sessions match that search.' : 'No sessions found.'}
                </div>
              ) : (
                visible.map((s) => {
                  const key = `${s.harness_id}:${s.provider_session_id}`
                  const busy = busyKey === key
                  return (
                    <button
                      key={key}
                      disabled={busyKey !== null}
                      onClick={() => choose(s)}
                      className="w-full flex items-start justify-between gap-3 rounded-lg px-3 py-2 text-left hover:bg-slate-800/60 focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400 disabled:opacity-60"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-1.5">
                          <span
                            className={`rounded px-1.5 py-0.5 text-[10px] font-medium uppercase border shrink-0 ${harnessBadge(s.harness_id)}`}
                          >
                            {harnessLabel(s.harness_id)}
                          </span>
                          <span className="text-xs font-medium text-slate-100 truncate">
                            {s.title || s.provider_session_id}
                          </span>
                        </div>
                        <div className="mt-0.5 flex flex-wrap items-center gap-x-2.5 text-[10px] text-slate-500">
                          {s.workspace && <span className="font-mono truncate max-w-[320px]">{s.workspace}</span>}
                          {s.updated_at ? <span>{relativeTime(s.updated_at)}</span> : null}
                          {s.message_count != null && (
                            <span className="tabular-nums">
                              {s.message_count} msg{s.message_count === 1 ? '' : 's'}
                            </span>
                          )}
                        </div>
                      </div>
                      <span
                        className={`shrink-0 inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-[11px] font-medium ${
                          s.thread_id
                            ? 'bg-slate-900 border-slate-700 text-slate-200'
                            : 'bg-cyan-500/15 border-cyan-500/30 text-cyan-200'
                        }`}
                      >
                        {busy ? (
                          <Loader2 className="h-3 w-3 animate-spin" />
                        ) : s.thread_id ? (
                          <CheckCircle2 className="h-3 w-3 text-emerald-400" />
                        ) : (
                          <History className="h-3 w-3" />
                        )}
                        {s.thread_id ? 'Open' : busy ? 'Resuming...' : 'Resume'}
                      </span>
                    </button>
                  )
                })
              )}
            </div>
          </>
        )}
      </div>
    </div>
  )
}

/** Numbered choices ("❯ 1. Yes", "2) No") in a terminal dialog; pressing the digit picks one. */
function numberedChoices(summary: string): { key: string; label: string }[] {
  const seen = new Set<string>()
  const out: { key: string; label: string }[] = []
  for (const line of summary.split('\n')) {
    const m = /^\s*(?:[❯›>]\s*)?([1-9])[.)]\s+(.+?)\s*$/.exec(line)
    if (m && !seen.has(m[1])) {
      seen.add(m[1])
      out.push({ key: m[1], label: m[2] })
    }
  }
  return out
}

const DIALOG_KEYS: { key: string; label: string; aria: string }[] = [
  { key: 'Up', label: '↑', aria: 'Up arrow' },
  { key: 'Down', label: '↓', aria: 'Down arrow' },
  { key: 'Enter', label: 'Enter', aria: 'Enter' },
  { key: 'Escape', label: 'Esc', aria: 'Escape' },
]

/**
 * A dialog the hosted agent TUI is showing (folder trust, tool permission, picker), mirrored
 * into the chat. The message waits behind it; the keys here answer it without opening the terminal.
 */
export function TerminalDialogCard({
  threadId,
  harnessLabel,
  summary,
  onOpenTerminal,
}: {
  threadId: string
  harnessLabel: string
  summary: string
  onOpenTerminal: () => void
}) {
  const [sending, setSending] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const choices = useMemo(() => numberedChoices(summary), [summary])

  const press = async (key: string) => {
    setSending(key)
    setErr(null)
    try {
      await api.answerTerminalDialog(threadId, key)
    } catch (e) {
      setErr(errorText(e))
    } finally {
      setSending(null)
    }
  }

  const btn =
    'inline-flex min-h-8 items-center justify-center rounded-lg border px-2.5 text-xs font-medium transition-colors focus:outline-none focus-visible:ring-2 disabled:opacity-50'
  return (
    <div
      role="group"
      aria-label={`${harnessLabel} is waiting for an answer in its terminal`}
      className="space-y-2 rounded-lg border border-amber-500/40 bg-amber-500/10 p-2.5 text-xs text-amber-100"
    >
      <div className="flex items-center gap-2">
        <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-300" />
        <span className="min-w-0 flex-1 font-medium">
          {harnessLabel} is waiting for an answer in its terminal. Your message is sent once it's answered.
        </span>
      </div>
      {summary && (
        <pre className="max-h-48 overflow-auto whitespace-pre-wrap break-words rounded-md border border-slate-800 bg-slate-950/80 p-2 font-mono text-[11px] leading-snug text-slate-200">
          {summary}
        </pre>
      )}
      <div className="flex flex-wrap items-center gap-1.5">
        {choices.map((c) => (
          <button
            key={c.key}
            type="button"
            disabled={sending !== null}
            onClick={() => void press(c.key)}
            className={`${btn} border-amber-500/40 bg-amber-500/15 text-amber-50 hover:bg-amber-500/25 focus-visible:ring-amber-400`}
          >
            {sending === c.key ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : null}
            {c.key}. {c.label.length > 40 ? `${c.label.slice(0, 40)}…` : c.label}
          </button>
        ))}
        {DIALOG_KEYS.map((k) => (
          <button
            key={k.key}
            type="button"
            aria-label={k.aria}
            disabled={sending !== null}
            onClick={() => void press(k.key)}
            className={`${btn} min-w-8 border-slate-700 bg-slate-900 text-slate-200 hover:bg-slate-800 focus-visible:ring-cyan-400`}
          >
            {sending === k.key ? <Loader2 className="h-3 w-3 animate-spin" /> : k.label}
          </button>
        ))}
        <button
          type="button"
          onClick={onOpenTerminal}
          className={`${btn} ml-auto gap-1 border-slate-700 bg-slate-900 text-slate-300 hover:bg-slate-800 focus-visible:ring-cyan-400`}
        >
          <Terminal className="h-3.5 w-3.5" />
          Open terminal
        </button>
      </div>
      {err && <p className="text-rose-300">{err}</p>}
    </div>
  )
}
