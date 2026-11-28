import { ChevronDown, ChevronRight, Pin, Plus, Terminal as TerminalIcon, Trash2 } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import type { TmuxSession } from '../types/api'

export type SessionGroupId = 'shell' | 'claude' | 'codex' | 'opencode' | 'antigravity' | 'other'

interface GroupMeta {
  id: SessionGroupId
  label: string
  /** Tailwind class for the small colour dot / icon of this group. */
  dot: string
}

/** Display order: Shell sessions are pinned first, unrecognised names last. */
const GROUPS: GroupMeta[] = [
  { id: 'shell', label: 'Shells', dot: 'bg-cyan-400' },
  { id: 'claude', label: 'Claude', dot: 'bg-amber-300' },
  { id: 'codex', label: 'Codex', dot: 'bg-emerald-300' },
  { id: 'opencode', label: 'OpenCode', dot: 'bg-violet-400' },
  { id: 'antigravity', label: 'Antigravity', dot: 'bg-sky-300' },
  { id: 'other', label: 'Other', dot: 'bg-slate-500' },
]

const PREFIX_TO_GROUP: Record<string, SessionGroupId> = {
  shell: 'shell',
  claude: 'claude',
  codex: 'codex',
  opencode: 'opencode',
  antigravity: 'antigravity',
  agy: 'antigravity',
}

/** Managed sessions are named `<harness>-<id>`; anything else lands in "Other". */
export function sessionGroupOf(name: string): SessionGroupId {
  const m = /^([a-z]+)-./i.exec(name)
  return (m && PREFIX_TO_GROUP[m[1].toLowerCase()]) || 'other'
}

export interface SessionGroup extends GroupMeta {
  sessions: TmuxSession[]
}

export function groupSessions(sessions: TmuxSession[]): SessionGroup[] {
  const buckets = new Map<SessionGroupId, TmuxSession[]>()
  for (const s of sessions) {
    const g = sessionGroupOf(s.name)
    const list = buckets.get(g)
    if (list) list.push(s)
    else buckets.set(g, [s])
  }
  // Shells are always shown (even when empty) so a new shell is one click away.
  return GROUPS.map((g) => ({ ...g, sessions: buckets.get(g.id) ?? [] })).filter(
    (g) => g.id === 'shell' || g.sessions.length > 0,
  )
}

const COLLAPSED_KEY = 'aod-terminal-collapsed-groups'

function readCollapsed(): Set<SessionGroupId> {
  try {
    const raw = localStorage.getItem(COLLAPSED_KEY)
    const parsed: unknown = raw ? JSON.parse(raw) : []
    return new Set(Array.isArray(parsed) ? (parsed as SessionGroupId[]) : [])
  } catch {
    return new Set()
  }
}

interface SessionGroupsProps {
  sessions: TmuxSession[]
  activeSession: string | null
  onSelectSession: (name: string) => void
  onKillSession: (name: string) => void
  onNewShell: () => void
  creating: boolean
}

/** Desktop: collapsible, harness-grouped session list (Shells pinned first). */
export function SessionGroupsSidebar({
  sessions,
  activeSession,
  onSelectSession,
  onKillSession,
  onNewShell,
  creating,
}: SessionGroupsProps) {
  const groups = useMemo(() => groupSessions(sessions), [sessions])
  const [collapsed, setCollapsed] = useState<Set<SessionGroupId>>(readCollapsed)

  useEffect(() => {
    try {
      localStorage.setItem(COLLAPSED_KEY, JSON.stringify([...collapsed]))
    } catch {
      // storage unavailable (private mode / quota) — collapse state just isn't remembered
    }
  }, [collapsed])

  const toggle = (id: SessionGroupId) =>
    setCollapsed((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })

  return (
    <nav
      aria-label="tmux sessions"
      className="hidden lg:flex w-60 shrink-0 flex-col gap-2 overflow-y-auto pr-1"
      data-testid="session-groups"
    >
      {groups.map((g) => {
        const isCollapsed = collapsed.has(g.id)
        const isShell = g.id === 'shell'
        // A collapsed group still shows the active session, so you never lose sight of it.
        const visible = isCollapsed ? g.sessions.filter((s) => s.name === activeSession) : g.sessions
        return (
          <section
            key={g.id}
            data-group={g.id}
            className={
              isShell
                ? 'rounded-xl border border-cyan-500/35 bg-cyan-500/[0.06] p-1.5'
                : 'rounded-xl border border-slate-800/80 bg-slate-900/40 p-1.5'
            }
          >
            <div className="flex items-center gap-1">
              <button
                onClick={() => toggle(g.id)}
                aria-expanded={!isCollapsed}
                className="flex flex-1 min-w-0 items-center gap-1.5 rounded-md px-1.5 py-1 text-left text-[11px] font-semibold uppercase tracking-wide text-slate-400 hover:bg-slate-800/60 hover:text-slate-200"
                title={isCollapsed ? `Expand ${g.label}` : `Collapse ${g.label}`}
              >
                {isCollapsed ? (
                  <ChevronRight className="h-3.5 w-3.5 shrink-0" />
                ) : (
                  <ChevronDown className="h-3.5 w-3.5 shrink-0" />
                )}
                {isShell ? (
                  <Pin className="h-3 w-3 shrink-0 text-cyan-300" />
                ) : (
                  <span className={`h-2 w-2 shrink-0 rounded-full ${g.dot}`} />
                )}
                <span className={`truncate ${isShell ? 'text-cyan-200' : ''}`}>{g.label}</span>
                <span
                  data-testid="group-count"
                  className={`ml-auto rounded-full px-1.5 py-px text-[10px] font-medium normal-case tracking-normal ${
                    isShell ? 'bg-cyan-500/20 text-cyan-200' : 'bg-slate-800 text-slate-300'
                  }`}
                >
                  {g.sessions.length}
                </span>
              </button>
              {isShell && (
                <button
                  onClick={onNewShell}
                  disabled={creating}
                  className="rounded-md p-1 text-cyan-300 hover:bg-cyan-500/20 disabled:opacity-50"
                  title="New shell session"
                  aria-label="New shell session"
                >
                  <Plus className="h-3.5 w-3.5" />
                </button>
              )}
            </div>

            {visible.length > 0 && (
              <ul className="mt-1 flex flex-col gap-0.5">
                {visible.map((s) => (
                  <SessionRow
                    key={s.name}
                    session={s}
                    active={s.name === activeSession}
                    onSelect={() => onSelectSession(s.name)}
                    onKill={() => onKillSession(s.name)}
                  />
                ))}
              </ul>
            )}
            {!isCollapsed && g.sessions.length === 0 && (
              <p className="px-2 py-1.5 text-[11px] text-slate-500">No shell sessions yet.</p>
            )}
          </section>
        )
      })}
    </nav>
  )
}

function SessionRow({
  session,
  active,
  onSelect,
  onKill,
}: {
  session: TmuxSession
  active: boolean
  onSelect: () => void
  onKill: () => void
}) {
  return (
    <li
      data-session={session.name}
      className={`group flex items-center gap-1 rounded-lg border px-1.5 py-1 text-xs transition-colors ${
        active
          ? 'bg-cyan-500/15 border-cyan-500/40 text-cyan-200'
          : 'border-transparent text-slate-300 hover:bg-slate-800/70'
      }`}
    >
      <button
        onClick={onSelect}
        aria-current={active ? 'true' : undefined}
        className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
        title={`${session.name} (${session.current_command})${session.attached ? ' · attached elsewhere' : ''}`}
      >
        <TerminalIcon className="h-3 w-3 shrink-0 opacity-70" />
        <span className="truncate font-mono">{session.name}</span>
        {session.attached && (
          <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-400" aria-label="attached" />
        )}
        <span className="ml-auto shrink-0 pl-1 text-[10px] text-slate-500">{session.current_command}</span>
      </button>
      <button
        onClick={onKill}
        className={`shrink-0 rounded p-0.5 text-slate-500 hover:text-rose-400 ${
          active ? '' : 'opacity-0 group-hover:opacity-100 focus:opacity-100'
        }`}
        title={`Kill tmux session ${session.name}`}
        aria-label={`Kill tmux session ${session.name}`}
      >
        <Trash2 className="h-3 w-3" />
      </button>
    </li>
  )
}

/** Mobile / narrow: a single grouped dropdown (native optgroups) plus kill for the active session. */
export function SessionGroupsPicker({
  sessions,
  activeSession,
  onSelectSession,
  onKillSession,
}: Omit<SessionGroupsProps, 'onNewShell' | 'creating'>) {
  const groups = useMemo(() => groupSessions(sessions).filter((g) => g.sessions.length > 0), [sessions])
  if (sessions.length === 0) return null
  return (
    <div className="flex lg:hidden items-center gap-2" data-testid="session-picker">
      <TerminalIcon className="h-4 w-4 shrink-0 text-slate-500" />
      <select
        aria-label="tmux session"
        value={activeSession ?? ''}
        onChange={(e) => e.target.value && onSelectSession(e.target.value)}
        className="min-w-0 flex-1 rounded-lg bg-slate-900 border border-slate-800 px-2.5 py-2 text-sm font-mono text-slate-100 focus:outline-none focus:border-cyan-500"
      >
        {!activeSession && <option value="">Select a session…</option>}
        {groups.map((g) => (
          <optgroup key={g.id} label={`${g.label} (${g.sessions.length})${g.id === 'shell' ? ' · pinned' : ''}`}>
            {g.sessions.map((s) => (
              <option key={s.name} value={s.name}>
                {s.name} · {s.current_command}
              </option>
            ))}
          </optgroup>
        ))}
      </select>
      {activeSession && (
        <button
          onClick={() => onKillSession(activeSession)}
          className="shrink-0 rounded-lg border border-slate-800 bg-slate-900 p-2 text-slate-400 hover:text-rose-400"
          title={`Kill tmux session ${activeSession}`}
          aria-label={`Kill tmux session ${activeSession}`}
        >
          <Trash2 className="h-4 w-4" />
        </button>
      )}
    </div>
  )
}
