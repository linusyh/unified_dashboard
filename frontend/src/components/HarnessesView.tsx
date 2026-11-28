import { Bot, CheckCircle2, KeyRound, MessageSquare, RefreshCw, Sparkles, Terminal, XCircle } from 'lucide-react'
import type { HarnessStatus } from '../types/api'

interface HarnessesViewProps {
  harnesses: HarnessStatus[]
  loading: boolean
  onRefresh: () => void
  onStartHarnessChat: (harnessId: string) => void
  onOpenHarnessTerminal: (harnessId: string, mode: 'cli' | 'login') => void
}

export function HarnessesView({
  harnesses,
  loading,
  onRefresh,
  onStartHarnessChat,
  onOpenHarnessTerminal,
}: HarnessesViewProps) {
  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">AI Agents &amp; Accounts</h1>
          <p className="text-xs text-slate-400">
            Delegated native authentication across your subscriptions. Launch or re-authenticate any CLI in a persistent tmux terminal.
          </p>
        </div>
        <button
          onClick={onRefresh}
          disabled={loading}
          className="inline-flex items-center gap-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-3 py-1.5 text-xs font-medium text-slate-200 disabled:opacity-50"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          Re-check Auth
        </button>
      </div>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-4">
        {harnesses.map((h) => (
          <div
            key={h.id}
            className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-5 flex flex-col justify-between gap-4"
          >
            <div className="space-y-3">
              <div className="flex items-start justify-between gap-2">
                <div className="flex items-center gap-2.5">
                  <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-slate-800 border border-slate-700 text-cyan-400">
                    <Bot className="h-4 w-4" />
                  </div>
                  <div>
                    <h2 className="text-sm font-semibold text-slate-100">{h.name}</h2>
                    <div className="text-[11px] text-slate-400">{h.vendor}</div>
                  </div>
                </div>

                <span
                  className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[11px] font-medium ${
                    h.authenticated
                      ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30'
                      : 'bg-amber-500/15 text-amber-300 border border-amber-500/30'
                  }`}
                >
                  {h.authenticated ? <CheckCircle2 className="h-3 w-3" /> : <XCircle className="h-3 w-3" />}
                  {h.status_label}
                </span>
              </div>

              <p className="text-xs text-slate-400 leading-relaxed">{h.description}</p>

              <dl className="space-y-1.5 rounded-lg bg-slate-950/70 border border-slate-800/80 p-3 text-xs">
                <div className="flex justify-between gap-2">
                  <dt className="text-slate-500">Version</dt>
                  <dd className="font-mono text-slate-200 truncate">{h.version ?? '—'}</dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt className="text-slate-500">Binary / API</dt>
                  <dd className="font-mono text-slate-300 truncate max-w-[180px]" title={h.binary_path ?? ''}>
                    {h.binary_path ?? 'Not found'}
                  </dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt className="text-slate-500">Subscription</dt>
                  <dd className="text-slate-200 capitalize">{h.subscription ?? '—'}</dd>
                </div>
                {h.account && (
                  <div className="flex justify-between gap-2">
                    <dt className="text-slate-500">Account</dt>
                    <dd className="text-slate-200 truncate max-w-[180px]">{h.account}</dd>
                  </div>
                )}
              </dl>

              <div className="text-[11px] text-slate-400">{h.message}</div>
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

      {/* Phase 2-3 Pluggable Adapter Note */}
      <div className="rounded-xl bg-slate-900/50 border border-dashed border-slate-700/80 p-5 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
        <div className="flex items-start gap-3">
          <Sparkles className="h-5 w-5 text-cyan-400 shrink-0 mt-0.5" />
          <div>
            <div className="text-sm font-semibold text-slate-100">Ready for Phase 2 (Unified Chat) &amp; Phase 3 (Shared Brain)</div>
            <p className="text-xs text-slate-400 mt-0.5">
              Each provider above implements the pluggable <code className="text-cyan-300">HarnessAdapter</code> backend contract.
              Adding more subscriptions, isolated profiles (<code className="text-slate-300">CLAUDE_CONFIG_DIR</code>, <code className="text-slate-300">CODEX_HOME</code>),
              and cross-harness context sharing will plug into this exact registry.
            </p>
          </div>
        </div>
      </div>
    </div>
  )
}
