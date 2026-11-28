import { FitAddon } from '@xterm/addon-fit'
import { WebLinksAddon } from '@xterm/addon-web-links'
import { Terminal as XTerm } from '@xterm/xterm'
import { Plus, RefreshCw, Terminal as TerminalIcon, Trash2 } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { api, wsUrl } from '../api/client'
import type { AccentColor, ThemeMode, TmuxSession } from '../types/api'

interface TerminalViewProps {
  sessions: TmuxSession[]
  activeSession: string | null
  onSelectSession: (name: string) => void
  onRefreshSessions: () => Promise<void>
  themeMode: ThemeMode
  accentColor: AccentColor
}

const ACCENT_HEX: Record<AccentColor, string> = {
  green: '#4ade80',
  orange: '#fb923c',
  purple: '#c084fc',
  cyan: '#22d3ee',
}

function buildXtermTheme(mode: ThemeMode, accent: AccentColor) {
  if (mode === 'light') {
    return {
      background: '#fafafa',
      foreground: '#18181b',
      cursor: ACCENT_HEX[accent],
      selectionBackground: '#d4d4d8',
      black: '#18181b',
      brightBlack: '#71717a',
      cyan: '#0891b2',
      green: '#16a34a',
      yellow: '#ca8a04',
      red: '#dc2626',
      blue: '#2563eb',
      magenta: '#9333ea',
    }
  }
  return {
    background: '#050507',
    foreground: '#f4f4f6',
    cursor: ACCENT_HEX[accent],
    selectionBackground: '#27272a',
    black: '#0d0d10',
    brightBlack: '#52525b',
    cyan: '#22d3ee',
    green: '#4ade80',
    yellow: '#fbbf24',
    red: '#fb7185',
    blue: '#60a5fa',
    magenta: '#c084fc',
  }
}

const MOBILE_KEYS: Array<{ label: string; seq: string }> = [
  { label: 'Esc', seq: '\x1b' },
  { label: 'Tab', seq: '\t' },
  { label: 'Ctrl+C', seq: '\x03' },
  { label: 'Ctrl+D', seq: '\x04' },
  { label: 'Ctrl+L', seq: '\x0c' },
  { label: 'tmux (^B)', seq: '\x02' },
  { label: '↑', seq: '\x1b[A' },
  { label: '↓', seq: '\x1b[B' },
  { label: '←', seq: '\x1b[D' },
  { label: '→', seq: '\x1b[C' },
]

export function TerminalView({
  sessions,
  activeSession,
  onSelectSession,
  onRefreshSessions,
  themeMode,
  accentColor,
}: TerminalViewProps) {
  const containerRef = useRef<HTMLDivElement | null>(null)
  const termRef = useRef<XTerm | null>(null)
  const wsRef = useRef<WebSocket | null>(null)
  const [newName, setNewName] = useState('')
  const [creating, setCreating] = useState(false)
  const [reconnectSeq, setReconnectSeq] = useState(0)
  const [status, setStatus] = useState<'idle' | 'connecting' | 'connected' | 'closed'>('idle')
  const [error, setError] = useState<string | null>(null)

  const createPreset = async (prefix: string, command?: string) => {
    setError(null)
    setCreating(true)
    const suffix = Math.random().toString(36).slice(2, 6)
    const name = `${prefix}-${suffix}`
    try {
      await api.createTerminalSession(name, command)
      await onRefreshSessions()
      onSelectSession(name)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setCreating(false)
    }
  }

  const createCustom = async () => {
    const trimmed = newName.trim().replace(/[^a-zA-Z0-9_-]/g, '-')
    if (!trimmed) return
    setError(null)
    setCreating(true)
    try {
      await api.createTerminalSession(trimmed)
      setNewName('')
      await onRefreshSessions()
      onSelectSession(trimmed)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setCreating(false)
    }
  }

  const killSession = async (name: string) => {
    setError(null)
    try {
      await api.killTerminalSession(name)
      await onRefreshSessions()
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
  }

  const sendRaw = (seq: string) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ type: 'input', data: seq }))
      termRef.current?.focus()
    }
  }

  useEffect(() => {
    if (!activeSession || !containerRef.current) {
      setStatus('idle')
      return
    }

    const term = new XTerm({
      cursorBlink: true,
      fontSize: 13,
      fontFamily: 'JetBrains Mono, Fira Code, ui-monospace, SFMono-Regular, Menlo, monospace',
      theme: buildXtermTheme(themeMode, accentColor),
      scrollback: 10000,
    })

    const fitAddon = new FitAddon()
    term.loadAddon(fitAddon)
    term.loadAddon(new WebLinksAddon())
    term.open(containerRef.current)
    fitAddon.fit()
    term.focus()
    termRef.current = term

    setStatus('connecting')
    const socket = new WebSocket(
      wsUrl(`/ws/terminal/${encodeURIComponent(activeSession)}?rows=${term.rows}&cols=${term.cols}`),
    )
    wsRef.current = socket

    socket.onopen = () => {
      setStatus('connected')
      fitAddon.fit()
      socket.send(JSON.stringify({ type: 'resize', rows: term.rows, cols: term.cols }))
    }

    socket.onmessage = (evt) => {
      term.write(String(evt.data))
    }

    socket.onclose = () => {
      setStatus('closed')
      term.write('\r\n\x1b[33m[disconnected — tmux session remains alive on host]\x1b[0m\r\n')
    }

    const dataDisp = term.onData((data) => {
      if (socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: 'input', data }))
      }
    })

    const resizeObs = new ResizeObserver(() => {
      try {
        fitAddon.fit()
        if (socket.readyState === WebSocket.OPEN) {
          socket.send(JSON.stringify({ type: 'resize', rows: term.rows, cols: term.cols }))
        }
      } catch {
        // ignore resize race on unmount
      }
    })
    resizeObs.observe(containerRef.current)

    const fitTimer = window.setTimeout(() => {
      try {
        fitAddon.fit()
        if (socket.readyState === WebSocket.OPEN) {
          socket.send(JSON.stringify({ type: 'resize', rows: term.rows, cols: term.cols }))
        }
      } catch {
        // ignore
      }
    }, 120)

    return () => {
      window.clearTimeout(fitTimer)
      resizeObs.disconnect()
      dataDisp.dispose()
      socket.close()
      term.dispose()
      wsRef.current = null
      termRef.current = null
    }
  }, [activeSession, reconnectSeq])

  // Live-update xterm colors when switching Dark/Light or Accent without reconnecting
  useEffect(() => {
    if (termRef.current) {
      termRef.current.options.theme = buildXtermTheme(themeMode, accentColor)
    }
  }, [themeMode, accentColor])

  return (
    <div className="flex flex-col h-[calc(100vh-5.5rem)] md:h-[calc(100vh-3rem)] gap-3">
      {/* Header & Quick Presets */}
      <div className="flex flex-col gap-2 lg:flex-row lg:items-center lg:justify-between">
        <div className="flex flex-wrap items-center gap-2">
          <button
            disabled={creating}
            onClick={() => createPreset('shell')}
            className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/15 hover:bg-cyan-500/25 border border-cyan-500/30 px-2.5 py-1.5 text-xs font-medium text-cyan-200 disabled:opacity-50"
          >
            <Plus className="h-3.5 w-3.5" />
            {creating ? 'Creating...' : 'Shell'}
          </button>
          <button
            disabled={creating}
            onClick={() => createPreset('claude', 'claude')}
            className="inline-flex items-center gap-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-2.5 py-1.5 text-xs font-medium text-slate-100 disabled:opacity-50"
          >
            <Plus className="h-3.5 w-3.5 text-amber-300" />
            Claude CLI
          </button>
          <button
            disabled={creating}
            onClick={() => createPreset('codex', 'codex')}
            className="inline-flex items-center gap-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-2.5 py-1.5 text-xs font-medium text-slate-100 disabled:opacity-50"
          >
            <Plus className="h-3.5 w-3.5 text-emerald-300" />
            Codex CLI
          </button>
        </div>

        <div className="flex items-center gap-2">
          <input
            value={newName}
            onChange={(e) => setNewName(e.target.value)}
            onKeyDown={(e) => e.key === 'Enter' && createCustom()}
            placeholder="Custom session name..."
            className="w-44 rounded-lg bg-slate-900 border border-slate-800 px-2.5 py-1.5 text-xs text-slate-100 placeholder:text-slate-500 focus:outline-none focus:border-cyan-500"
          />
          <button
            onClick={createCustom}
            className="rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-2.5 py-1.5 text-xs font-medium text-slate-200"
          >
            Create
          </button>
          <button
            onClick={() => onRefreshSessions()}
            className="rounded-lg bg-slate-900 hover:bg-slate-800 border border-slate-800 p-1.5 text-slate-400 hover:text-slate-100"
            title="Refresh sessions"
          >
            <RefreshCw className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      {error && (
        <div className="rounded-lg bg-rose-500/10 border border-rose-500/30 px-3 py-2 text-xs text-rose-200">
          {error}
        </div>
      )}

      {/* Session Tabs */}
      <div className="flex items-center gap-1.5 overflow-x-auto pb-1">
        {sessions.map((s) => {
          const active = s.name === activeSession
          return (
            <div
              key={s.name}
              className={`inline-flex items-center gap-2 rounded-lg border px-2.5 py-1.5 text-xs shrink-0 transition-colors ${
                active
                  ? 'bg-cyan-500/15 border-cyan-500/40 text-cyan-200'
                  : 'bg-slate-900/75 border-slate-800 text-slate-300 hover:bg-slate-800/80'
              }`}
            >
              <button onClick={() => onSelectSession(s.name)} className="flex items-center gap-1.5 font-mono">
                <TerminalIcon className="h-3 w-3" />
                {s.name}
                <span className="text-[10px] text-slate-400">({s.current_command})</span>
              </button>
              <button
                onClick={() => killSession(s.name)}
                className="text-slate-500 hover:text-rose-400 p-0.5"
                title={`Kill tmux session ${s.name}`}
              >
                <Trash2 className="h-3 w-3" />
              </button>
            </div>
          )
        })}
      </div>

      {/* Terminal Viewport */}
      <div className="flex-1 min-h-0 rounded-xl bg-slate-950 border border-slate-800/90 flex flex-col overflow-hidden">
        <div className="flex items-center justify-between px-3 py-1.5 bg-slate-900/80 border-b border-slate-800 text-[11px] text-slate-400">
          <span className="font-mono">
            {activeSession ? `tmux attach -t ${activeSession}` : 'No session selected'}
          </span>
          <div className="flex items-center gap-2">
            {status === 'closed' && activeSession && (
              <button
                onClick={() => setReconnectSeq((n) => n + 1)}
                className="rounded bg-slate-800 hover:bg-slate-700 px-2 py-0.5 text-[11px] text-cyan-300"
              >
                Reconnect
              </button>
            )}
            <span
              className={
                status === 'connected'
                  ? 'text-emerald-400'
                  : status === 'connecting'
                    ? 'text-amber-400'
                    : 'text-slate-500'
              }
            >
              {status}
            </span>
          </div>
        </div>

        {activeSession ? (
          <div ref={containerRef} className="flex-1 min-h-0 w-full overflow-hidden" />
        ) : (
          <div className="flex-1 flex flex-col items-center justify-center gap-3 text-slate-400 p-6 text-center">
            <TerminalIcon className="h-8 w-8 text-slate-600" />
            <div className="text-sm font-medium text-slate-200">Persistent Host Terminal (tmux)</div>
            <p className="text-xs text-slate-400 max-w-md">
              Launch a Shell, Claude CLI, or Codex CLI above. Sessions persist in tmux on your CachyOS host across browser reloads and Tailscale switches.
            </p>
          </div>
        )}

        {/* Touch / Mobile Modifier Bar */}
        {activeSession && (
          <div className="flex items-center gap-1.5 overflow-x-auto px-2.5 py-2 bg-slate-900/90 border-t border-slate-800">
            {MOBILE_KEYS.map((k) => (
              <button
                key={k.label}
                onClick={() => sendRaw(k.seq)}
                className="rounded-md bg-slate-800 hover:bg-slate-700 active:bg-cyan-500/30 border border-slate-700 px-2.5 py-1 text-[11px] font-mono text-slate-200 shrink-0"
              >
                {k.label}
              </button>
            ))}
          </div>
        )}
      </div>
    </div>
  )
}
