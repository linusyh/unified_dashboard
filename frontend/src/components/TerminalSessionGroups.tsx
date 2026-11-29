import {
  ChevronDown,
  ChevronRight,
  Clock,
  History,
  Layers,
  MessageSquare,
  Pin,
  Plus,
  Terminal as TerminalIcon,
  Trash2,
} from 'lucide-react'
import { useEffect, useMemo, useState, useSyncExternalStore } from 'react'
import type { TmuxSession } from '../types/api'
import { HarnessIcon } from './HarnessIcon'

export type SessionGroupId = 'shell' | 'claude' | 'codex' | 'opencode' | 'antigravity' | 'hermes' | 'other'

interface GroupMeta {
  id: SessionGroupId
  label: string
  /** Tailwind class for the small colour dot of this group (used when it has no harness icon). */
  dot: string
}

/** Display order: Shell sessions are pinned first, unrecognised names last. */
const GROUPS: GroupMeta[] = [
  { id: 'shell', label: 'Shells', dot: 'bg-cyan-400' },
  { id: 'claude', label: 'Claude', dot: 'bg-amber-300' },
  { id: 'codex', label: 'Codex', dot: 'bg-emerald-300' },
  { id: 'opencode', label: 'OpenCode', dot: 'bg-violet-400' },
  { id: 'antigravity', label: 'Antigravity', dot: 'bg-sky-300' },
  { id: 'hermes', label: 'Hermes', dot: 'bg-rose-400' },
  { id: 'other', label: 'Other', dot: 'bg-slate-500' },
]

const HARNESS_GROUPS: ReadonlySet<SessionGroupId> = new Set(['claude', 'codex', 'opencode', 'antigravity', 'hermes'])

const PREFIX_TO_GROUP: Record<string, SessionGroupId> = {
  shell: 'shell',
  claude: 'claude',
  codex: 'codex',
  opencode: 'opencode',
  antigravity: 'antigravity',
  agy: 'antigravity',
  hermes: 'hermes',
}

/** Name-prefix fallback: managed sessions are named `<harness>-<id>`. */
function groupFromName(name: string): SessionGroupId {
  const m = /^([a-z]+)-./i.exec(name)
  return (m && PREFIX_TO_GROUP[m[1].toLowerCase()]) || 'other'
}

/**
 * The session's group: the backend-resolved harness (tmux `@aod_harness` tag, else the CLI
 * actually running in the pane), so a renamed session keeps its group. Falls back to the name
 * prefix for older backends; anything unrecognised lands in "Other".
 */
export function sessionGroupOf(s: TmuxSession): SessionGroupId {
  if (s.harness && GROUPS.some((g) => g.id === s.harness)) return s.harness as SessionGroupId
  if (s.harness === undefined) return groupFromName(s.name)
  return 'other'
}

export const AGENT_GROUPS: ReadonlySet<SessionGroupId> = new Set(['claude', 'codex', 'opencode', 'antigravity', 'hermes'])

/** Hint for the "Open in Unified Chat" action; null when the session can be opened. */
export function openInChatBlocker(s: TmuxSession): string | null {
  if (!AGENT_GROUPS.has(sessionGroupOf(s))) return 'Not an agent session'
  if (s.thread_id || s.provider_session_id) return null
  return 'No chat thread or provider session detected for this session (start the CLI on a session, or use Drop to Terminal from Unified Chat)'
}

/** Unix seconds the session was last used (output or attach); falls back to its creation time. */
export function lastUsedOf(s: TmuxSession): number {
  return s.last_used || Math.max(s.activity ?? 0, s.last_attached ?? 0) || s.created || 0
}

/** Newest-used first; ties broken by name so the order is stable across refreshes. */
export function sortByLastUsed(sessions: TmuxSession[]): TmuxSession[] {
  return [...sessions].sort((a, b) => lastUsedOf(b) - lastUsedOf(a) || a.name.localeCompare(b.name))
}

export interface SessionGroup extends GroupMeta {
  sessions: TmuxSession[]
}

export function groupSessions(
  sessions: TmuxSession[],
  sort: (sessions: TmuxSession[]) => TmuxSession[] = sortByLastUsed,
): SessionGroup[] {
  const buckets = new Map<SessionGroupId, TmuxSession[]>()
  for (const s of sort(sessions)) {
    const g = sessionGroupOf(s)
    const list = buckets.get(g)
    if (list) list.push(s)
    else buckets.set(g, [s])
  }
  // Shells are always shown (even when empty) so a new shell is one click away.
  return GROUPS.map((g) => ({ ...g, sessions: buckets.get(g.id) ?? [] })).filter(
    (g) => g.id === 'shell' || g.sessions.length > 0,
  )
}

// ---------------------------------------------------------------------------------------------
// Relative "last used" times

/** "just now" / "3 min ago" / "2 h ago" / "5 d ago". */
export function formatRelative(unixSeconds: number, nowMs: number): string {
  if (!unixSeconds) return 'unknown'
  const diff = Math.max(0, Math.round(nowMs / 1000 - unixSeconds))
  if (diff < 45) return 'just now'
  const min = Math.round(diff / 60)
  if (min < 60) return `${min} min ago`
  const h = Math.round(diff / 3600)
  if (h < 48) return `${h} h ago`
  return `${Math.round(diff / 86400)} d ago`
}

function formatFull(unixSeconds: number): string {
  return unixSeconds ? new Date(unixSeconds * 1000).toLocaleString() : 'unknown'
}

/** Current time, refreshed every `intervalMs`. Only the session list re-renders, never the xterm. */
function useNow(intervalMs = 30_000): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), intervalMs)
    return () => window.clearInterval(id)
  }, [intervalMs])
  return now
}

// ---------------------------------------------------------------------------------------------
// Grouped / Recent mode: a tiny shared store so the sidebar and the mobile picker stay in sync
// without lifting state into TerminalView (which would re-render the terminal).

export type SessionOrderMode = 'grouped' | 'recent'
const MODE_KEY = 'aod-terminal-session-order'
const modeListeners = new Set<() => void>()

function readMode(): SessionOrderMode {
  try {
    return localStorage.getItem(MODE_KEY) === 'recent' ? 'recent' : 'grouped'
  } catch {
    return 'grouped'
  }
}

let currentMode: SessionOrderMode = readMode()

function setMode(mode: SessionOrderMode) {
  currentMode = mode
  try {
    localStorage.setItem(MODE_KEY, mode)
  } catch {
    // storage unavailable — the mode just isn't remembered
  }
  modeListeners.forEach((l) => l())
}

function subscribeMode(cb: () => void) {
  modeListeners.add(cb)
  return () => {
    modeListeners.delete(cb)
  }
}

function useSessionOrderMode(): SessionOrderMode {
  return useSyncExternalStore(subscribeMode, () => currentMode)
}

function OrderToggle({ compact = false }: { compact?: boolean }) {
  const mode = useSessionOrderMode()
  const opts: { id: SessionOrderMode; label: string; icon: typeof Layers; title: string }[] = [
    { id: 'grouped', label: 'Grouped', icon: Layers, title: 'Group by harness (each group sorted by last use)' },
    { id: 'recent', label: 'Recent', icon: History, title: 'All sessions in one list, most recently used first' },
  ]
  return (
    <div
      role="group"
      aria-label="Session order"
      data-testid="session-order-toggle"
      className="grid shrink-0 grid-cols-2 gap-0.5 rounded-lg border border-slate-800/80 bg-slate-950/80 p-0.5 text-[11px]"
    >
      {opts.map((o) => {
        const Icon = o.icon
        const on = mode === o.id
        return (
          <button
            key={o.id}
            onClick={() => setMode(o.id)}
            aria-pressed={on}
            title={o.title}
            aria-label={compact ? o.label : undefined}
            className={`inline-flex items-center justify-center gap-1 rounded-md font-medium transition-colors ${
              compact ? 'px-2 py-1.5' : 'px-2 py-1'
            } ${on ? 'bg-slate-800 text-slate-100' : 'text-slate-400 hover:text-slate-200'}`}
          >
            <Icon className="h-3 w-3 shrink-0" />
            {!compact && o.label}
          </button>
        )
      })}
    </div>
  )
}

function GroupGlyph({ group, className = 'h-3 w-3' }: { group: SessionGroupId; className?: string }) {
  if (group === 'shell') return <Pin aria-hidden="true" className={`${className} shrink-0 text-cyan-300`} />
  if (HARNESS_GROUPS.has(group)) return <HarnessIcon harness={group} className={className} />
  return <TerminalIcon aria-hidden="true" className={`${className} shrink-0 text-slate-500`} />
}

// ---------------------------------------------------------------------------------------------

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
  /** "Open in Unified Chat" for agent sessions; omitted -> the action is hidden. */
  onOpenInChat?: (session: TmuxSession) => void
}

const SORT_HINT = 'sorted by last use, newest first'

/** Desktop: collapsible, harness-grouped session list (Shells pinned first), or one flat Recent list. */
export function SessionGroupsSidebar({
  sessions,
  activeSession,
  onSelectSession,
  onKillSession,
  onNewShell,
  creating,
  onOpenInChat,
}: SessionGroupsProps) {
  const mode = useSessionOrderMode()
  const now = useNow()
  // While the pointer is over the list, freeze the order: the 15s refresh re-sorts
  // by activity, and a row must never move out from under a click.
  const [frozenRank, setFrozenRank] = useState<Map<string, number> | null>(null)
  const sorter = useMemo(() => {
    if (!frozenRank) return sortByLastUsed
    return (list: TmuxSession[]) =>
      sortByLastUsed(list).sort(
        (a, b) => (frozenRank.get(a.name) ?? Infinity) - (frozenRank.get(b.name) ?? Infinity),
      )
  }, [frozenRank])
  const groups = useMemo(() => groupSessions(sessions, sorter), [sessions, sorter])
  const recent = useMemo(() => sorter(sessions), [sessions, sorter])
  const freezeOrder = () => {
    if (!frozenRank) setFrozenRank(new Map(sortByLastUsed(sessions).map((s, i) => [s.name, i])))
  }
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

  const newShellButton = (
    <button
      onClick={onNewShell}
      disabled={creating}
      className="rounded-md p-1 text-cyan-300 hover:bg-cyan-500/20 disabled:opacity-50"
      title="New shell session"
      aria-label="New shell session"
    >
      <Plus className="h-3.5 w-3.5" />
    </button>
  )

  return (
    <nav
      aria-label="tmux sessions"
      className="hidden lg:flex w-60 shrink-0 flex-col gap-2 overflow-y-auto pr-1"
      data-testid="session-groups"
      data-mode={mode}
      data-order-frozen={frozenRank ? 'true' : undefined}
      onPointerEnter={freezeOrder}
      onPointerLeave={() => setFrozenRank(null)}
      onFocus={freezeOrder}
      onBlur={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setFrozenRank(null)
      }}
    >
      <OrderToggle />

      {mode === 'recent' ? (
        <section data-group="recent" className="rounded-xl border border-slate-800/80 bg-slate-900/40 p-1.5">
          <div className="flex items-center gap-1">
            <div
              className="flex flex-1 min-w-0 items-center gap-1.5 px-1.5 py-1 text-[11px] font-semibold uppercase tracking-wide text-slate-400"
              title={`All sessions, ${SORT_HINT}`}
            >
              <History className="h-3 w-3 shrink-0" />
              <span className="truncate">Recent</span>
              <span className="truncate text-[10px] font-normal normal-case tracking-normal text-slate-500">
                · last used
              </span>
              <span
                data-testid="group-count"
                className="ml-auto rounded-full bg-slate-800 px-1.5 py-px text-[10px] font-medium normal-case tracking-normal text-slate-300"
              >
                {recent.length}
              </span>
            </div>
            {newShellButton}
          </div>
          {recent.length > 0 ? (
            <ul className="mt-1 flex flex-col gap-0.5">
              {recent.map((s) => (
                <SessionRow
                  key={s.name}
                  session={s}
                  now={now}
                  showGroup
                  active={s.name === activeSession}
                  onSelect={() => onSelectSession(s.name)}
                  onKill={() => onKillSession(s.name)}
                  onOpenInChat={onOpenInChat}
                />
              ))}
            </ul>
          ) : (
            <p className="px-2 py-1.5 text-[11px] text-slate-500">No sessions yet.</p>
          )}
        </section>
      ) : (
        groups.map((g) => {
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
                  title={`${isCollapsed ? 'Expand' : 'Collapse'} ${g.label} · ${SORT_HINT}`}
                >
                  {isCollapsed ? (
                    <ChevronRight className="h-3.5 w-3.5 shrink-0" />
                  ) : (
                    <ChevronDown className="h-3.5 w-3.5 shrink-0" />
                  )}
                  {isShell || HARNESS_GROUPS.has(g.id) ? (
                    <GroupGlyph group={g.id} />
                  ) : (
                    <span className={`h-2 w-2 shrink-0 rounded-full ${g.dot}`} />
                  )}
                  <span className={`truncate ${isShell ? 'text-cyan-200' : ''}`}>{g.label}</span>
                  <span data-testid="sort-hint" className="sr-only">
                    ({SORT_HINT})
                  </span>
                  <Clock aria-hidden="true" className="h-2.5 w-2.5 shrink-0 opacity-60" />
                  <span
                    data-testid="group-count"
                    className={`ml-auto rounded-full px-1.5 py-px text-[10px] font-medium normal-case tracking-normal ${
                      isShell ? 'bg-cyan-500/20 text-cyan-200' : 'bg-slate-800 text-slate-300'
                    }`}
                  >
                    {g.sessions.length}
                  </span>
                </button>
                {isShell && newShellButton}
              </div>

              {visible.length > 0 && (
                <ul className="mt-1 flex flex-col gap-0.5">
                  {visible.map((s) => (
                    <SessionRow
                      key={s.name}
                      session={s}
                      now={now}
                      active={s.name === activeSession}
                      onSelect={() => onSelectSession(s.name)}
                      onKill={() => onKillSession(s.name)}
                      onOpenInChat={onOpenInChat}
                    />
                  ))}
                </ul>
              )}
              {!isCollapsed && g.sessions.length === 0 && (
                <p className="px-2 py-1.5 text-[11px] text-slate-500">No shell sessions yet.</p>
              )}
            </section>
          )
        })
      )}
    </nav>
  )
}

function SessionRow({
  session,
  now,
  showGroup = false,
  active,
  onSelect,
  onKill,
  onOpenInChat,
}: {
  session: TmuxSession
  now: number
  /** Recent mode: show which group the session belongs to, and highlight personal shells. */
  showGroup?: boolean
  active: boolean
  onSelect: () => void
  onKill: () => void
  onOpenInChat?: (session: TmuxSession) => void
}) {
  const used = lastUsedOf(session)
  const rel = formatRelative(used, now)
  const group = sessionGroupOf(session)
  const chatBlocker = onOpenInChat && AGENT_GROUPS.has(group) ? openInChatBlocker(session) : undefined
  const markShell = showGroup && group === 'shell'
  return (
    <li
      data-session={session.name}
      data-last-used={used}
      data-shell={markShell ? 'true' : undefined}
      className={`group flex items-center gap-1 rounded-lg border px-1.5 py-1 text-xs transition-colors ${
        active
          ? 'bg-cyan-500/15 border-cyan-500/40 text-cyan-200'
          : markShell
            ? 'border-cyan-500/25 bg-cyan-500/[0.06] text-slate-300 hover:bg-slate-800/70'
            : 'border-transparent text-slate-300 hover:bg-slate-800/70'
      }`}
    >
      <button
        onClick={onSelect}
        aria-current={active ? 'true' : undefined}
        className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
        title={`${session.name} (${session.current_command})${session.attached ? ' · attached elsewhere' : ''}\nActive ${rel} · ${formatFull(used)}`}
      >
        {showGroup ? <GroupGlyph group={group} /> : <TerminalIcon className="h-3 w-3 shrink-0 opacity-70" />}
        <span className="truncate font-mono">{session.name}</span>
        {session.attached && (
          <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-400" aria-label="attached" />
        )}
        <span className="ml-auto shrink-0 pl-1 text-[10px] text-slate-500 group-hover:hidden group-focus-within:hidden">
          {session.current_command}
        </span>
        <span
          data-testid="last-used"
          className="ml-auto hidden shrink-0 pl-1 text-[10px] text-slate-400 group-hover:inline group-focus-within:inline"
        >
          active {rel}
        </span>
      </button>
      {chatBlocker !== undefined && (
        <button
          onClick={() => onOpenInChat?.(session)}
          disabled={chatBlocker !== null}
          data-testid="open-in-chat"
          className={`shrink-0 rounded p-0.5 text-slate-500 hover:text-cyan-300 disabled:cursor-not-allowed disabled:hover:text-slate-500 ${
            chatBlocker
              ? active
                ? 'opacity-40'
                : 'opacity-0 group-hover:opacity-40 focus:opacity-40'
              : active
                ? ''
                : 'opacity-0 group-hover:opacity-100 focus:opacity-100'
          }`}
          title={chatBlocker ?? `Open ${session.name} in Unified Chat`}
          aria-label={`Open ${session.name} in Unified Chat`}
        >
          <MessageSquare className="h-3 w-3" />
        </button>
      )}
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

/** Mobile / narrow: one dropdown (grouped optgroups or a flat Recent list) plus kill for the active session. */
export function SessionGroupsPicker({
  sessions,
  activeSession,
  onSelectSession,
  onKillSession,
}: Omit<SessionGroupsProps, 'onNewShell' | 'creating' | 'onOpenInChat'>) {
  const mode = useSessionOrderMode()
  const now = useNow()
  const groups = useMemo(() => groupSessions(sessions).filter((g) => g.sessions.length > 0), [sessions])
  const recent = useMemo(() => sortByLastUsed(sessions), [sessions])
  if (sessions.length === 0) return null
  const optionLabel = (s: TmuxSession, markShell: boolean) =>
    `${markShell ? '◆ ' : ''}${s.name} · ${s.current_command} · ${formatRelative(lastUsedOf(s), now)}`
  return (
    <div className="flex lg:hidden items-center gap-2" data-testid="session-picker" data-mode={mode}>
      <TerminalIcon className="h-4 w-4 shrink-0 text-slate-500" />
      <select
        aria-label="tmux session"
        value={activeSession ?? ''}
        onChange={(e) => e.target.value && onSelectSession(e.target.value)}
        className="min-w-0 flex-1 rounded-lg bg-slate-900 border border-slate-800 px-2.5 py-2 text-sm font-mono text-slate-100 focus:outline-none focus:border-cyan-500"
      >
        {!activeSession && <option value="">Select a session…</option>}
        {mode === 'recent' ? (
          <optgroup label={`Recent (${recent.length}) · last used first · ◆ = shell`}>
            {recent.map((s) => (
              <option key={s.name} value={s.name}>
                {optionLabel(s, sessionGroupOf(s) === 'shell')}
              </option>
            ))}
          </optgroup>
        ) : (
          groups.map((g) => (
            <optgroup
              key={g.id}
              label={`${g.label} (${g.sessions.length})${g.id === 'shell' ? ' · pinned' : ''} · last used first`}
            >
              {g.sessions.map((s) => (
                <option key={s.name} value={s.name}>
                  {optionLabel(s, false)}
                </option>
              ))}
            </optgroup>
          ))
        )}
      </select>
      <OrderToggle compact />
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
