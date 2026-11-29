import { useState } from 'react'
import { Bot, CheckCircle2, Globe, KeyRound, MessageSquare, RefreshCw, Terminal, XCircle } from 'lucide-react'
import { RemoteMcpPanel } from './RemoteMcpPanel'
import type { HarnessStatus } from '../types/api'

interface HarnessesViewProps {
  harnesses: HarnessStatus[]
  loading: boolean
  onRefresh: () => void
  onStartHarnessChat: (harnessId: string) => void
  onOpenHarnessTerminal: (harnessId: string, mode: 'cli' | 'login') => void
}

type CredTab = 'agents' | 'remote'
const TAB_KEY = 'aod.credentials.tab'

export function HarnessesView({
  harnesses,
  loading,
  onRefresh,
  onStartHarnessChat,
  onOpenHarnessTerminal,
}: HarnessesViewProps) {
  const [tab, setTab] = useState<CredTab>(() => {
    try {
      return localStorage.getItem(TAB_KEY) === 'remote' ? 'remote' : 'agents'
    } catch {
      return 'agents'
    }
  })
  const pick = (t: CredTab) => {
    setTab(t)
    try {
      localStorage.setItem(TAB_KEY, t)
    } catch {
      /* ignore */
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0">
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">Credentials</h1>
          <p className="text-xs text-slate-400">
            {tab === 'agents'
              ? 'Delegated native authentication across your subscriptions. Launch or re-authenticate any CLI in a persistent tmux terminal.'
              : 'Tokens that let agents on your other tailnet machines use the shared-brain MCP tools.'}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2 self-start sm:self-auto">
          <div className="inline-flex items-center rounded-lg border border-slate-800 bg-slate-900 p-0.5 text-xs" role="tablist">
            {(
              [
                { id: 'agents', label: 'Agents', icon: Bot },
                { id: 'remote', label: 'Remote access', icon: Globe },
              ] as const
            ).map((t) => {
              const Icon = t.icon
              const active = tab === t.id
              return (
                <button
                  key={t.id}
                  role="tab"
                  aria-selected={active}
                  onClick={() => pick(t.id)}
                  className={`inline-flex min-h-10 items-center gap-1.5 rounded-md border px-3 py-1.5 font-medium transition-colors sm:min-h-0 ${
                    active
                      ? 'border-cyan-500/30 bg-cyan-500/15 text-cyan-300'
                      : 'border-transparent text-slate-400 hover:text-slate-100'
                  }`}
                >
                  <Icon className="h-3.5 w-3.5" />
                  {t.label}
                </button>
              )
            })}
          </div>
          {tab === 'agents' && (
        <button
          onClick={onRefresh}
          disabled={loading}
          className="shrink-0 inline-flex items-center gap-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-3 py-1.5 text-xs font-medium text-slate-200 disabled:opacity-50"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          Re-check Auth
        </button>
          )}
        </div>
      </div>

      {tab === 'remote' && <RemoteMcpPanel />}

      {tab === 'agents' && (
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2 2xl:grid-cols-3">
        {harnesses.map((h) => (
          <div
            key={h.id}
            className="min-w-0 rounded-xl bg-slate-900/75 border border-slate-800/80 p-5 flex flex-col justify-between gap-4"
          >
            <div className="space-y-3">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="flex min-w-0 items-center gap-2.5">
                  <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-slate-800 border border-slate-700 text-cyan-400">
                    <Bot className="h-4 w-4" />
                  </div>
                  <div className="min-w-0">
                    <h2 className="text-sm font-semibold text-slate-100 break-words">{h.name}</h2>
                    <div className="text-[11px] text-slate-400">{h.vendor}</div>
                  </div>
                </div>

                <span
                  className={`inline-flex max-w-full items-center gap-1 rounded-full px-2.5 py-0.5 text-[11px] font-medium ${
                    h.authenticated
                      ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30'
                      : 'bg-amber-500/15 text-amber-300 border border-amber-500/30'
                  }`}
                >
                  {h.authenticated ? <CheckCircle2 className="h-3 w-3 shrink-0" /> : <XCircle className="h-3 w-3 shrink-0" />}
                  <span className="break-words">{h.status_label}</span>
                </span>
              </div>

              <p className="text-xs text-slate-400 leading-relaxed break-words">{h.description}</p>

              <dl className="space-y-1.5 rounded-lg bg-slate-950/70 border border-slate-800/80 p-3 text-xs">
                <div className="flex justify-between gap-3">
                  <dt className="shrink-0 text-slate-500">Version</dt>
                  <dd className="min-w-0 text-right font-mono text-slate-200 break-words">{h.version ?? '—'}</dd>
                </div>
                <div className="flex justify-between gap-3">
                  <dt className="shrink-0 text-slate-500">Binary / API</dt>
                  <dd className="min-w-0 text-right font-mono text-slate-300 break-all" title={h.binary_path ?? ''}>
                    {h.binary_path ?? 'Not found'}
                  </dd>
                </div>
                <div className="flex justify-between gap-3">
                  <dt className="shrink-0 text-slate-500">Subscription</dt>
                  <dd className="min-w-0 text-right text-slate-200 capitalize break-words">{h.subscription ?? '—'}</dd>
                </div>
                {h.account && (
                  <div className="flex justify-between gap-3">
                    <dt className="shrink-0 text-slate-500">Account</dt>
                    <dd className="min-w-0 text-right text-slate-200 break-all">{h.account}</dd>
                  </div>
                )}
              </dl>

              <div className="text-[11px] text-slate-400 break-words">{h.message}</div>
            </div>

            <div className="flex flex-wrap gap-2 pt-2 border-t border-slate-800/70">
              <button
                onClick={() => onStartHarnessChat(h.id)}
                className="flex-1 inline-flex items-center justify-center gap-1.5 rounded-lg bg-cyan-500/15 hover:bg-cyan-500/25 border border-cyan-500/30 px-3 py-2 text-xs font-medium text-cyan-200 transition-colors"
              >
                <MessageSquare className="h-3.5 w-3.5" />
                New Chat
              </button>
              {h.supports_terminal && (
                <>
                  <button
                    onClick={() => onOpenHarnessTerminal(h.id, 'cli')}
                    className="inline-flex items-center justify-center gap-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-3 py-2 text-xs font-medium text-slate-200 transition-colors"
                  >
                    <Terminal className="h-3.5 w-3.5" />
                    CLI
                  </button>
                  <button
                    onClick={() => onOpenHarnessTerminal(h.id, 'login')}
                    className="inline-flex items-center justify-center gap-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-3 py-2 text-xs font-medium text-slate-200 transition-colors"
                    title={h.login_command ?? 'Authenticate'}
                  >
                    <KeyRound className="h-3.5 w-3.5" />
                  </button>
                </>
              )}
            </div>
          </div>
        ))}
      </div>
      )}
    </div>
  )
}
