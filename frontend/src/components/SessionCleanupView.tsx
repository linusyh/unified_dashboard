import { AlertTriangle, ArrowDown, ArrowUp, Loader2, Lock, MemoryStick, RefreshCw, ShieldAlert, X } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, formatBytes } from '../api/client'
import type { CleanupInventory, CleanupResult, CleanupSession } from '../types/api'
import { HarnessIcon } from './HarnessIcon'

type SortKey = 'memory' | 'idle' | 'name'
const IDLE_KEY = 'aod.cleanup.idleHours'

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}

function idleText(seconds: number): string {
  if (seconds < 60) return 'now'
  if (seconds < 3600) return `${Math.round(seconds / 60)} min`
  if (seconds < 86400 * 2) return `${(seconds / 3600).toFixed(seconds < 36000 ? 1 : 0)} h`
  return `${Math.round(seconds / 86400)} d`
}

function dateText(ts: number | null): string {
  if (!ts) return '—'
  return new Date(ts * 1000).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}

/** What runs in the session: the agent/program, not the shell around it. */
function runningText(s: CleanupSession): string {
  const shells = new Set(['zsh', 'bash', 'sh', 'fish', 'dash', 'tmux: server', 'tmux'])
  // Claude Code's main process is named after its version (e.g. 2.1.332).
  const progs = s.programs.filter((p) => !shells.has(p) && !/^\d+(\.\d+)+$/.test(p))
  return progs.length ? progs.slice(0, 3).join(', ') : s.current_command || '—'
}

export function SessionCleanupView({ onOpenThread }: { onOpenThread: (threadId: string) => void }) {
  const [inv, setInv] = useState<CleanupInventory | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [sort, setSort] = useState<{ key: SortKey; desc: boolean }>({ key: 'memory', desc: true })
  const [showProtected, setShowProtected] = useState(true)
  const [idleHours, setIdleHours] = useState<number>(() => {
    try {
      const v = Number(localStorage.getItem(IDLE_KEY))
      return Number.isFinite(v) && v > 0 ? v : 6
    } catch {
      return 6
    }
  })
  const [confirm, setConfirm] = useState<CleanupSession[] | null>(null)
  const [ending, setEnding] = useState(false)
  const [result, setResult] = useState<CleanupResult | null>(null)
  const dialogRef = useRef<HTMLDialogElement>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const next = await api.cleanupInventory()
      setInv(next)
      // Drop selections for sessions that are gone.
      setSelected((prev) => new Set([...prev].filter((n) => next.sessions.some((s) => s.name === n))))
    } catch (err) {
      setError(errorText(err))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    try {
      localStorage.setItem(IDLE_KEY, String(idleHours))
    } catch {
      /* ignore */
    }
  }, [idleHours])

  useEffect(() => {
    const d = dialogRef.current
    if (!d) return
    if (confirm && !d.open) d.showModal()
    if (!confirm && d.open) d.close()
  }, [confirm])

  const sessions = inv?.sessions ?? []
  const rows = useMemo(() => {
    const list = showProtected ? sessions : sessions.filter((s) => !s.protected.length && !s.blocked)
    const dir = sort.desc ? -1 : 1
    return [...list].sort((a, b) => {
      if (sort.key === 'name') return dir * a.name.localeCompare(b.name)
      if (sort.key === 'idle') return dir * (a.idle_seconds - b.idle_seconds)
      return dir * (a.memory_total - b.memory_total)
    })
  }, [sessions, sort, showProtected])

  const idleCandidates = sessions.filter(
    (s) => !s.protected.length && !s.blocked && s.idle_seconds >= idleHours * 3600,
  )
  const selectedRows = sessions.filter((s) => selected.has(s.name))
  const sum = (list: CleanupSession[]) => list.reduce((n, s) => n + s.memory_total, 0)
  const swapTotal = sessions.reduce((n, s) => n + s.memory_swap, 0)

  const toggle = (name: string) =>
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(name)) next.delete(name)
      else next.add(name)
      return next
    })

  const sortBy = (key: SortKey) =>
    setSort((cur) => (cur.key === key ? { key, desc: !cur.desc } : { key, desc: key !== 'name' }))

  const end = async () => {
    if (!confirm) return
    setEnding(true)
    setError(null)
    try {
      const res = await api.endSessions(
        confirm.map((s) => s.name),
        confirm.filter((s) => s.protected.length).map((s) => s.name),
      )
      setResult(res)
      setConfirm(null)
      setSelected(new Set())
      await load()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setEnding(false)
    }
  }

  const SortHead = ({ k, label, className = '' }: { k: SortKey; label: string; className?: string }) => (
    <th className={`px-2 py-2 font-medium ${className}`}>
      <button type="button" onClick={() => sortBy(k)} className="inline-flex items-center gap-1 hover:text-slate-100">
        {label}
        {sort.key === k && (sort.desc ? <ArrowDown className="h-3 w-3" /> : <ArrowUp className="h-3 w-3" />)}
      </button>
    </th>
  )

  return (
    <div className="space-y-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">
            System Health <span className="text-slate-500">/</span> Session cleanup
          </h1>
          <p className="text-xs text-slate-400">
            tmux sessions and the memory their processes hold (RAM + swap). Ending an agent's session frees it; the
            chat thread stays, and the agent resumes the conversation on its next message.
          </p>
        </div>
        <button
          onClick={() => void load()}
          disabled={loading}
          className="inline-flex shrink-0 items-center gap-1.5 self-start rounded-lg border border-slate-700 bg-slate-800 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-700 disabled:opacity-50"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          Refresh
        </button>
      </div>

      {inv && (
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
          {[
            ['Sessions', String(sessions.length)],
            ['Memory held', formatBytes(inv.total_memory)],
            ['Of which in swap', formatBytes(swapTotal)],
            [`Idle > ${idleHours} h (unprotected)`, `${idleCandidates.length} · ${formatBytes(sum(idleCandidates))}`],
          ].map(([label, value]) => (
            <div key={label} className="rounded-xl border border-slate-800/80 bg-slate-900/75 px-4 py-3">
              <div className="text-[11px] text-slate-400">{label}</div>
              <div className="text-lg font-semibold tabular-nums text-slate-100">{value}</div>
            </div>
          ))}
        </div>
      )}

      <div className="flex flex-wrap items-center gap-2 rounded-xl border border-slate-800/80 bg-slate-900/75 px-3 py-2.5 text-xs">
        <label className="inline-flex items-center gap-1.5 text-slate-300">
          Idle more than
          <input
            type="number"
            min={0.5}
            step={0.5}
            value={idleHours}
            onChange={(e) => setIdleHours(Math.max(0.5, Number(e.target.value) || 0.5))}
            className="w-16 rounded-md border border-slate-700 bg-slate-950 px-2 py-1 text-base tabular-nums text-slate-100 focus:border-cyan-500 focus:outline-none md:text-xs"
          />
          hours
        </label>
        <button
          type="button"
          disabled={!idleCandidates.length}
          onClick={() => setConfirm(idleCandidates)}
          className="inline-flex items-center gap-1.5 rounded-md border border-rose-500/40 bg-rose-500/10 px-2.5 py-1.5 font-medium text-rose-200 hover:bg-rose-500/20 disabled:opacity-40"
        >
          End all idle &gt; {idleHours} h…
        </button>
        <button
          type="button"
          disabled={!idleCandidates.length}
          onClick={() => setSelected(new Set(idleCandidates.map((s) => s.name)))}
          className="rounded-md border border-slate-700 px-2.5 py-1.5 text-slate-300 hover:bg-slate-800 disabled:opacity-40"
        >
          Select them
        </button>
        <span className="mx-1 hidden h-5 w-px bg-slate-800 sm:block" />
        <button
          type="button"
          disabled={!selectedRows.length}
          onClick={() => setConfirm(selectedRows)}
          className="inline-flex items-center gap-1.5 rounded-md bg-rose-500 px-2.5 py-1.5 font-semibold text-white hover:bg-rose-400 disabled:opacity-40"
        >
          End selected ({selectedRows.length}{selectedRows.length ? ` · ${formatBytes(sum(selectedRows))}` : ''})…
        </button>
        {selectedRows.length > 0 && (
          <button type="button" onClick={() => setSelected(new Set())} className="text-slate-400 hover:text-slate-200">
            Clear
          </button>
        )}
        <label className="ml-auto inline-flex items-center gap-1.5 text-slate-400">
          <input type="checkbox" checked={showProtected} onChange={(e) => setShowProtected(e.target.checked)} />
          Show protected
        </label>
      </div>

      {error && <p className="text-xs text-rose-300">{error}</p>}
      {result && (
        <div className="flex items-start justify-between gap-3 rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-2 text-xs text-emerald-200">
          <div>
            Ended {result.ended.length} session{result.ended.length === 1 ? '' : 's'}, about{' '}
            {formatBytes(result.freed_estimate)} freed.
            {result.refused.length > 0 && (
              <span className="text-amber-200">
                {' '}
                Not ended: {result.refused.map((r) => `${r.name} (${r.reason})`).join('; ')}.
              </span>
            )}
          </div>
          <button onClick={() => setResult(null)} aria-label="Dismiss">
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      <div className="overflow-x-auto rounded-xl border border-slate-800/80 bg-slate-900/75">
        <table className="w-full min-w-[44rem] text-left text-xs">
          <thead className="border-b border-slate-800 text-[11px] text-slate-400">
            <tr>
              <th className="w-8 px-3 py-2" />
              <SortHead k="name" label="Session" />
              <th className="px-2 py-2 font-medium">Running</th>
              <SortHead k="idle" label="Idle" />
              <th className="hidden px-2 py-2 font-medium lg:table-cell">Created</th>
              <SortHead k="memory" label="Memory (swap)" className="text-right" />
              <th className="px-2 py-2 font-medium">Status</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((s) => {
              const isSel = selected.has(s.name)
              return (
                <tr
                  key={s.name}
                  className={`border-b border-slate-800/60 last:border-0 ${isSel ? 'bg-rose-500/5' : ''} ${
                    s.protected.length || s.blocked ? 'text-slate-400' : 'text-slate-200'
                  }`}
                >
                  <td className="px-3 py-2">
                    <input
                      type="checkbox"
                      aria-label={`Select ${s.name}`}
                      checked={isSel}
                      disabled={!!s.blocked}
                      onChange={() => toggle(s.name)}
                    />
                  </td>
                  <td className="max-w-[16rem] px-2 py-2">
                    <div className="flex items-center gap-1.5">
                      {s.harness && <HarnessIcon harness={s.harness} />}
                      <span className="truncate font-mono text-slate-100">{s.name}</span>
                    </div>
                    {s.thread_id && (
                      <button
                        type="button"
                        onClick={() => onOpenThread(s.thread_id!)}
                        className="block max-w-full truncate text-[11px] text-cyan-300/80 hover:text-cyan-200"
                        title="Open the chat thread"
                      >
                        {s.thread_title || s.thread_id}
                      </button>
                    )}
                  </td>
                  <td className="max-w-[12rem] truncate px-2 py-2 font-mono text-[11px]" title={s.programs.join(', ')}>
                    {runningText(s)}
                  </td>
                  <td className="px-2 py-2 tabular-nums" title={`Last activity ${dateText(s.last_activity)}`}>
                    {idleText(s.idle_seconds)}
                  </td>
                  <td className="hidden px-2 py-2 tabular-nums lg:table-cell">{dateText(s.created)}</td>
                  <td className="px-2 py-2 text-right tabular-nums">
                    <span className="text-slate-100">{formatBytes(s.memory_total)}</span>
                    {s.memory_swap > 0 && <span className="text-slate-500"> ({formatBytes(s.memory_swap)})</span>}
                  </td>
                  <td className="px-2 py-2">
                    <div className="flex flex-wrap gap-1">
                      {s.blocked && (
                        <span className="inline-flex items-center gap-1 rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] text-rose-300">
                          <ShieldAlert className="h-3 w-3" />
                          {s.blocked}
                        </span>
                      )}
                      {s.protected.map((p) => (
                        <span
                          key={p}
                          className="inline-flex items-center gap-1 rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-300"
                        >
                          <Lock className="h-3 w-3" />
                          {p}
                        </span>
                      ))}
                    </div>
                  </td>
                </tr>
              )
            })}
            {inv && rows.length === 0 && (
              <tr>
                <td colSpan={7} className="px-3 py-6 text-center text-slate-500">
                  No sessions to show.
                </td>
              </tr>
            )}
            {!inv && (
              <tr>
                <td colSpan={7} className="px-3 py-6 text-center text-slate-500">
                  <Loader2 className="mx-auto h-4 w-4 animate-spin" />
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <p className="text-[11px] text-slate-500">
        <MemoryStick className="mr-1 inline h-3 w-3" />
        Memory is each session's whole process tree (proportional share, so shared libraries are not counted twice).
        Protected sessions (attached, named by you, or mid-turn) are never picked automatically; select one yourself to
        end it. A session running the dashboard itself can't be ended here.
      </p>

      <dialog
        ref={dialogRef}
        onClose={() => setConfirm(null)}
        className="m-auto w-[min(32rem,calc(100vw-2rem))] rounded-xl border border-slate-700 bg-slate-900 p-0 text-slate-200 backdrop:bg-black/60"
      >
        {confirm && (
          <div className="space-y-3 p-4">
            <h2 className="text-sm font-semibold text-slate-100">
              End {confirm.length} session{confirm.length === 1 ? '' : 's'} and free about {formatBytes(sum(confirm))}?
            </h2>
            <ul className="max-h-72 space-y-1 overflow-y-auto text-xs">
              {confirm.map((s) => (
                <li key={s.name} className="flex items-center justify-between gap-2 rounded bg-slate-950/70 px-2 py-1.5">
                  <span className="min-w-0 truncate">
                    <span className="font-mono">{s.name}</span>
                    {s.thread_title && <span className="text-slate-400"> · {s.thread_title}</span>}
                    {s.protected.length > 0 && (
                      <span className="ml-1 inline-flex items-center gap-1 text-amber-300">
                        <AlertTriangle className="h-3 w-3" />
                        {s.protected.join(', ')}
                      </span>
                    )}
                  </span>
                  <span className="shrink-0 tabular-nums text-slate-300">
                    {formatBytes(s.memory_total)} · idle {idleText(s.idle_seconds)}
                  </span>
                </li>
              ))}
            </ul>
            <p className="text-[11px] text-slate-400">
              The programs in these sessions are closed (tmux kill-session). Unsaved work in a shell or editor there is
              lost; chat threads keep their history.
            </p>
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setConfirm(null)}
                className="rounded-md border border-slate-700 px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={ending}
                onClick={() => void end()}
                className="inline-flex items-center gap-1.5 rounded-md bg-rose-500 px-3 py-1.5 text-xs font-semibold text-white hover:bg-rose-400 disabled:opacity-50"
              >
                {ending && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                End {confirm.length} session{confirm.length === 1 ? '' : 's'}
              </button>
            </div>
          </div>
        )}
      </dialog>
    </div>
  )
}
