import { FitAddon } from '@xterm/addon-fit'
import { WebLinksAddon } from '@xterm/addon-web-links'
import { Terminal as XTerm } from '@xterm/xterm'
import {
  Check,
  ChevronDown,
  Copy,
  FileText,
  Maximize2,
  MessageSquare,
  Minimize2,
  Pencil,
  Plus,
  RefreshCw,
  Search,
  ShieldAlert,
  Terminal as TerminalIcon,
  X,
} from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { api, wsUrl } from '../api/client'
import type { AccentColor, HarnessStatus, TmuxSession } from '../types/api'
import { TEXT_SIZE_EVENT, terminalFontSize } from '../utils/textSize'
import {
  AGENT_GROUPS,
  openInChatBlocker,
  SessionGroupsPicker,
  SessionGroupsSidebar,
  sessionGroupOf,
} from './TerminalSessionGroups'

/** Preset session-name prefix -> harness tag (keeps the group after a rename). */
const PRESET_HARNESS: Record<string, string> = {
  shell: 'shell',
  claude: 'claude',
  codex: 'codex',
  agy: 'antigravity',
  opencode: 'opencode',
  hermes: 'hermes',
}

/** "New session" buttons for agent CLIs, shown only when that CLI is installed. */
const CLI_PRESETS: Array<{ prefix: string; command: string; label: string; color: string; bypassFlag?: string }> = [
  { prefix: 'claude', command: 'claude', label: 'Claude CLI', color: 'text-amber-300', bypassFlag: '--dangerously-skip-permissions' },
  { prefix: 'codex', command: 'codex', label: 'Codex CLI', color: 'text-emerald-300', bypassFlag: '--dangerously-bypass-approvals-and-sandbox' },
  { prefix: 'agy', command: 'agy', label: 'Antigravity CLI', color: 'text-sky-300', bypassFlag: '--dangerously-skip-permissions' },
  { prefix: 'opencode', command: 'opencode', label: 'OpenCode', color: 'text-violet-400' },
  { prefix: 'hermes', command: 'hermes chat --cli', label: 'Hermes', color: 'text-rose-400', bypassFlag: '--yolo' },
]

function cliInstalled(h: HarnessStatus): boolean {
  // Antigravity also counts as installed through its desktop app, which has no `agy` to run.
  return h.installed && (h.id !== 'antigravity' || Boolean(h.details?.cli_path))
}

interface TerminalViewProps {
  harnesses: HarnessStatus[]
  sessions: TmuxSession[]
  activeSession: string | null
  onSelectSession: (name: string) => void
  onRefreshSessions: () => Promise<void>
  accentColor: AccentColor
  /** Session to open on mount (e.g. from the URL); ignored if it doesn't exist. */
  initialSession?: string | null
  /** Called whenever the selected session changes. */
  onSessionChange?: (name: string | null) => void
  /** Switch to Unified Chat with this thread selected ("Open in Unified Chat" on agent sessions). */
  onOpenThread?: (threadId: string) => void
}

const LAST_SESSION_KEY = 'aod-terminal-last-session'

function readLastSession(): string | null {
  try {
    return localStorage.getItem(LAST_SESSION_KEY)
  } catch {
    return null
  }
}

function writeLastSession(name: string) {
  try {
    localStorage.setItem(LAST_SESSION_KEY, name)
  } catch {
    // storage unavailable — the last session just isn't remembered
  }
}

// Page-lifetime state (survives the view unmounting when switching dashboard tabs).
// The remembered session is restored once per page load; after that the parent's
// activeSession (which it keeps across tab switches) is authoritative.
let restoredThisPageLoad = false
let lastAppliedInitialSession: string | null = null
const PAGE_LOADED_AT_MS = Date.now()

const ACCENT_HEX: Record<AccentColor, string> = {
  green: '#4ade80',
  orange: '#fb923c',
  purple: '#c084fc',
  cyan: '#22d3ee',
}

export function buildXtermTheme(accent: AccentColor) {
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

export const MOBILE_KEYS: Array<{ label: string; seq: string }> = [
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

// How many recently used sessions stay attached in the background.
const TERMINAL_POOL_SIZE = 4

interface PooledTerm {
  name: string
  host: HTMLDivElement
  term: XTerm
  fit: FitAddon
  socket: WebSocket
  status: 'connecting' | 'connected' | 'closed'
  dispose: () => void
}

export function TerminalView({
  harnesses,
  sessions,
  activeSession,
  onSelectSession,
  onRefreshSessions,
  accentColor,
  initialSession,
  onSessionChange,
  onOpenThread,
}: TerminalViewProps) {
  const presets = CLI_PRESETS.filter((p) =>
    harnesses.some((h) => h.id === PRESET_HARNESS[p.prefix] && cliInstalled(h)),
  )
  const [sessionToolsOpen, setSessionToolsOpen] = useState<boolean | null>(null)
  const showSessionTools = sessionToolsOpen ?? !activeSession
  const containerRef = useRef<HTMLDivElement | null>(null)
  const termRef = useRef<XTerm | null>(null)
  const fitRef = useRef<FitAddon | null>(null)
  const wsRef = useRef<WebSocket | null>(null)
  const [newName, setNewName] = useState('')
  const [creating, setCreating] = useState(false)
  const [skipPermissions, setSkipPermissions] = useState(false)
  const [reconnectSeq, setReconnectSeq] = useState(0)
  const [status, setStatus] = useState<'idle' | 'connecting' | 'connected' | 'closed'>('idle')
  const [error, setError] = useState<string | null>(null)
  const [isFullscreen, setIsFullscreen] = useState(false)
  const [renaming, setRenaming] = useState(false)
  const [renameDraft, setRenameDraft] = useState('')
  const [selectionText, setSelectionText] = useState('')
  const [copyToast, setCopyToast] = useState<string | null>(null)
  const [selectModeOpen, setSelectModeOpen] = useState(false)
  const [capturedText, setCapturedText] = useState('')
  const [captureLoading, setCaptureLoading] = useState(false)
  const [captureQuery, setCaptureQuery] = useState('')
  const [joinWrapped, setJoinWrapped] = useState(true)
  const capturePreRef = useRef<HTMLPreElement | null>(null)
  // Don't attach to anything until we've decided which session to restore,
  // so a reload doesn't briefly attach to the default session first.
  const [restoreDone, setRestoreDone] = useState(restoredThisPageLoad)
  const reportedSessionRef = useRef<string | null | undefined>(undefined)

  useEffect(() => {
    if (sessions.length === 0) return // wait for the session list to load
    const exists = (name: string | null | undefined): name is string => !!name && sessions.some((s) => s.name === name)

    if (initialSession && initialSession !== lastAppliedInitialSession) {
      lastAppliedInitialSession = initialSession
      if (exists(initialSession)) {
        restoredThisPageLoad = true
        setRestoreDone(true)
        if (initialSession !== activeSession) onSelectSession(initialSession)
        return
      }
    }

    if (!restoredThisPageLoad) {
      restoredThisPageLoad = true
      const remembered = readLastSession()
      // If the parent just pointed us at a session created after this page loaded
      // (e.g. "Open terminal" from Harnesses), respect it instead of the remembered one.
      const current = sessions.find((s) => s.name === activeSession)
      const currentIsFresh = !!current && current.created * 1000 >= PAGE_LOADED_AT_MS - 5000
      if (exists(remembered) && remembered !== activeSession && !currentIsFresh) {
        onSelectSession(remembered)
      }
    }
    setRestoreDone(true)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessions, initialSession])

  useEffect(() => {
    if (!restoreDone) return
    if (activeSession) writeLastSession(activeSession)
    if (reportedSessionRef.current !== activeSession) {
      reportedSessionRef.current = activeSession
      onSessionChange?.(activeSession)
    }
  }, [restoreDone, activeSession, onSessionChange])

  const flashCopyToast = (msg: string) => {
    setCopyToast(msg)
    window.setTimeout(() => setCopyToast((cur) => (cur === msg ? null : cur)), 2000)
  }

  const copyToClipboard = async (text: string, label = 'Copied') => {
    if (!text) return
    try {
      await navigator.clipboard.writeText(text)
      flashCopyToast(label)
    } catch {
      // Fallback for restricted clipboard contexts
      const ta = document.createElement('textarea')
      ta.value = text
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      document.body.removeChild(ta)
      flashCopyToast(label)
    }
  }

  const loadCaptureOverlay = async (join = joinWrapped) => {
    if (!activeSession) return
    setCaptureLoading(true)
    setError(null)
    try {
      const res = await api.captureTerminalPane(activeSession, 1500, join)
      setCapturedText(res.text)
      requestAnimationFrame(() => {
        if (capturePreRef.current) {
          capturePreRef.current.scrollTop = capturePreRef.current.scrollHeight
        }
      })
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setCaptureLoading(false)
    }
  }

  const openSelectMode = () => {
    setSelectModeOpen(true)
    setCaptureQuery('')
    loadCaptureOverlay(joinWrapped)
  }

  const copySelectionOrScreen = async () => {
    const sel = termRef.current?.getSelection() || ''
    if (sel) {
      await copyToClipboard(sel, `Copied ${sel.length} chars`)
      return
    }
    if (!activeSession) return
    try {
      const res = await api.captureTerminalPane(activeSession, 200, true)
      await copyToClipboard(res.text, 'Copied recent output')
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
  }

  const createPreset = async (prefix: string, command?: string) => {
    setError(null)
    setCreating(true)
    const suffix = Math.random().toString(36).slice(2, 6)
    const name = `${prefix}-${suffix}`
    try {
      // Tag the session with its harness so it keeps its group if renamed later.
      await api.createTerminalSession(name, command, undefined, PRESET_HARNESS[prefix])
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

  const [openingChat, setOpeningChat] = useState(false)
  const openInChat = async (session: TmuxSession) => {
    if (!onOpenThread || openInChatBlocker(session)) return
    setError(null)
    if (session.thread_id) {
      onOpenThread(session.thread_id)
      return
    }
    setOpeningChat(true)
    try {
      // A CLI session with no dashboard thread yet: adopt it into Unified Chat first.
      const res = await api.adoptNativeSession({
        harness_id: sessionGroupOf(session),
        provider_session_id: session.provider_session_id as string,
        workspace_path: session.current_path || undefined,
      })
      onOpenThread(res.thread.id)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setOpeningChat(false)
    }
  }
  const activeSessionInfo = activeSession ? sessions.find((s) => s.name === activeSession) : undefined
  const activeIsAgent = !!activeSessionInfo && AGENT_GROUPS.has(sessionGroupOf(activeSessionInfo))
  const activeChatBlocker = activeSessionInfo ? openInChatBlocker(activeSessionInfo) : null

  const killSession = async (name: string) => {
    setError(null)
    try {
      await api.killTerminalSession(name)
      await onRefreshSessions()
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
  }

  const startRename = () => {
    if (!activeSession) return
    setRenameDraft(activeSession)
    setRenaming(true)
    setError(null)
  }

  const commitRename = async () => {
    if (!activeSession) return
    const cleaned = renameDraft.trim().replace(/[^a-zA-Z0-9_-]/g, '-')
    if (!cleaned || cleaned === activeSession) {
      setRenaming(false)
      return
    }
    setError(null)
    try {
      const res = await api.renameTerminalSession(activeSession, cleaned)
      setRenaming(false)
      await onRefreshSessions()
      onSelectSession(res.new_name)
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

  // Keep-alive pool: the last few sessions stay attached in hidden hosts, so
  // switching back is instant (no reconnect, no tmux resize, no TUI repaint).
  // Stored in a ref so the xterm handlers created earlier always call the
  // latest helpers rather than the ones captured when the terminal was made.
  const poolRef = useRef(new Map<string, PooledTerm>())
  const activeNameRef = useRef<string | null>(null)
  const keyActionsRef = useRef({ copyToClipboard, loadCaptureOverlay, joinWrapped })
  keyActionsRef.current = { copyToClipboard, loadCaptureOverlay, joinWrapped }
  const lastReconnectSeq = useRef(reconnectSeq)
  const observedRef = useRef<{ el: HTMLDivElement; obs: ResizeObserver } | null>(null)

  const disposePooled = (name: string) => {
    const entry = poolRef.current.get(name)
    if (!entry) return
    poolRef.current.delete(name)
    entry.dispose()
  }

  const createPooled = (name: string, container: HTMLDivElement): PooledTerm => {
    const host = document.createElement('div')
    host.className = 'absolute inset-0'
    container.appendChild(host)

    const term = new XTerm({
      cursorBlink: true,
      fontSize: terminalFontSize(),
      fontFamily: 'JetBrains Mono, Fira Code, ui-monospace, SFMono-Regular, Menlo, monospace',
      theme: buildXtermTheme(accentColor),
      scrollback: 10000,
      macOptionClickForcesSelection: true,
      rightClickSelectsWord: true,
    })
    const isActive = () => activeNameRef.current === name && poolRef.current.get(name) === entry

    // Support native OSC 52 clipboard passthrough from tmux / TUIs (claude, codex, opencode, nvim)
    const osc52Disp = term.parser.registerOscHandler(52, (data) => {
      const idx = data.indexOf(';')
      if (idx === -1) return false
      const b64 = data.slice(idx + 1).trim()
      if (!b64 || b64 === '?') return false
      try {
        const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0))
        const decoded = new TextDecoder().decode(bytes)
        if (decoded && isActive()) keyActionsRef.current.copyToClipboard(decoded, 'Copied via OSC 52')
      } catch {
        // ignore invalid base64
      }
      return true
    })

    // Allow Cmd+C / Ctrl+Shift+C to copy active selection instead of sending SIGINT;
    // Cmd/Ctrl+Shift+S toggles clean Select/Copy text overlay.
    term.attachCustomKeyEventHandler((ev) => {
      if (ev.type !== 'keydown') return true
      const key = ev.key.toLowerCase()
      if ((ev.metaKey && !ev.ctrlKey && key === 'c') || (ev.ctrlKey && ev.shiftKey && key === 'c')) {
        const sel = term.getSelection()
        if (sel) {
          ev.preventDefault()
          keyActionsRef.current.copyToClipboard(sel, `Copied ${sel.length} chars`)
          return false
        }
      }
      if ((ev.metaKey || ev.ctrlKey) && ev.shiftKey && key === 's') {
        ev.preventDefault()
        setSelectModeOpen((open) => {
          const next = !open
          if (next) {
            setCaptureQuery('')
            keyActionsRef.current.loadCaptureOverlay(keyActionsRef.current.joinWrapped)
          }
          return next
        })
        return false
      }
      return true
    })

    const selDisp = term.onSelectionChange(() => {
      if (isActive()) setSelectionText(term.getSelection() || '')
    })

    const fit = new FitAddon()
    term.loadAddon(fit)
    term.loadAddon(new WebLinksAddon())
    term.open(host)
    try {
      fit.fit()
    } catch {
      // host may not be laid out yet
    }

    const socket = new WebSocket(
      wsUrl(`/ws/terminal/${encodeURIComponent(name)}?rows=${term.rows}&cols=${term.cols}`),
    )
    let disposed = false
    const entry: PooledTerm = {
      name,
      host,
      term,
      fit,
      socket,
      status: 'connecting',
      dispose: () => {
        if (disposed) return
        disposed = true
        // Detach handlers first: a closing socket must never touch a newer
        // terminal's status or write into a disposed xterm.
        socket.onopen = socket.onmessage = socket.onclose = null
        socket.close()
        osc52Disp.dispose()
        selDisp.dispose()
        dataDisp.dispose()
        term.dispose()
        host.remove()
      },
    }
    const setEntryStatus = (s: PooledTerm['status']) => {
      entry.status = s
      if (isActive()) setStatus(s)
    }

    socket.onopen = () => {
      setEntryStatus('connected')
      if (isActive()) {
        try {
          fit.fit()
        } catch {
          // ignore
        }
      }
      socket.send(JSON.stringify({ type: 'resize', rows: term.rows, cols: term.cols }))
    }
    socket.onmessage = (evt) => {
      term.write(String(evt.data))
    }
    socket.onclose = () => {
      setEntryStatus('closed')
      term.write('\r\n\x1b[33m[disconnected — tmux session remains alive on host]\x1b[0m\r\n')
    }

    const dataDisp = term.onData((data) => {
      if (socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: 'input', data }))
      }
    })

    return entry
  }

  const fitActive = () => {
    const entry = activeNameRef.current ? poolRef.current.get(activeNameRef.current) : undefined
    if (!entry) return
    try {
      const { rows, cols } = entry.term
      entry.fit.fit()
      if (entry.socket.readyState === WebSocket.OPEN && (rows !== entry.term.rows || cols !== entry.term.cols)) {
        entry.socket.send(JSON.stringify({ type: 'resize', rows: entry.term.rows, cols: entry.term.cols }))
      }
    } catch {
      // ignore resize race on unmount
    }
  }
  // Text size changed in the theme switcher (touch screens): every pooled terminal follows.
  useEffect(() => {
    const onTextSize = () => {
      for (const entry of poolRef.current.values()) entry.term.options.fontSize = terminalFontSize()
      fitActive()
    }
    window.addEventListener(TEXT_SIZE_EVENT, onTextSize)
    return () => window.removeEventListener(TEXT_SIZE_EVENT, onTextSize)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])


  useEffect(() => {
    const container = containerRef.current
    if (!restoreDone || !activeSession || !container) {
      activeNameRef.current = null
      setStatus('idle')
      return
    }

    // Reconnect button: rebuild only the active terminal.
    if (lastReconnectSeq.current !== reconnectSeq) {
      lastReconnectSeq.current = reconnectSeq
      disposePooled(activeSession)
    }

    activeNameRef.current = activeSession
    let entry = poolRef.current.get(activeSession)
    if (entry) {
      // Refresh LRU order; re-home the host if the container was re-mounted.
      poolRef.current.delete(activeSession)
      poolRef.current.set(activeSession, entry)
      if (entry.host.parentElement !== container) container.appendChild(entry.host)
    } else {
      entry = createPooled(activeSession, container)
      poolRef.current.set(activeSession, entry)
    }
    for (const [name, other] of poolRef.current) other.host.style.display = name === activeSession ? '' : 'none'

    // Evict least-recently-used terminals beyond the pool size.
    while (poolRef.current.size > TERMINAL_POOL_SIZE) {
      const oldest = poolRef.current.keys().next().value as string
      if (oldest === activeSession) break
      disposePooled(oldest)
    }

    // One observer for the shared container; only the visible terminal is fitted.
    if (observedRef.current?.el !== container) {
      observedRef.current?.obs.disconnect()
      const obs = new ResizeObserver(() => fitActive())
      obs.observe(container)
      observedRef.current = { el: container, obs }
    }

    termRef.current = entry.term
    fitRef.current = entry.fit
    wsRef.current = entry.socket
    setStatus(entry.status)
    setSelectionText(entry.term.getSelection() || '')
    setSelectModeOpen(false)
    fitActive()
    if (!window.matchMedia('(pointer: coarse)').matches) entry.term.focus()
    const fitTimer = window.setTimeout(fitActive, 120)
    return () => window.clearTimeout(fitTimer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeSession, reconnectSeq, restoreDone])

  // Drop pooled terminals whose tmux session is gone (killed or renamed).
  useEffect(() => {
    if (sessions.length === 0) return
    for (const name of [...poolRef.current.keys()]) {
      if (!sessions.some((s) => s.name === name)) disposePooled(name)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessions])

  // Tear everything down when the Terminal view unmounts.
  useEffect(() => {
    const pool = poolRef.current
    return () => {
      for (const entry of pool.values()) entry.dispose()
      pool.clear()
      observedRef.current?.obs.disconnect()
      observedRef.current = null
      wsRef.current = null
      termRef.current = null
      fitRef.current = null
    }
  }, [])

  // Refit terminal immediately when entering/exiting fullscreen
  useEffect(() => {
    const t = window.setTimeout(() => {
      try {
        fitRef.current?.fit()
        if (termRef.current && wsRef.current?.readyState === WebSocket.OPEN) {
          wsRef.current.send(JSON.stringify({ type: 'resize', rows: termRef.current.rows, cols: termRef.current.cols }))
        }
        if (!window.matchMedia('(pointer: coarse)').matches) termRef.current?.focus()
      } catch {
        // ignore
      }
    }, 60)
    return () => window.clearTimeout(t)
  }, [isFullscreen])

  // Keep terminal dark even in light mode; live-update cursor accent color
  useEffect(() => {
    for (const entry of poolRef.current.values()) entry.term.options.theme = buildXtermTheme(accentColor)
  }, [accentColor])

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-2 sm:gap-3">
      <button
        onClick={() => setSessionToolsOpen(!showSessionTools)}
        aria-expanded={showSessionTools}
        aria-controls="terminal-session-tools"
        className="flex min-h-11 shrink-0 items-center justify-between rounded-lg border border-slate-800 bg-slate-900 px-3 text-sm text-slate-200 sm:hidden"
      >
        Session controls
        <ChevronDown className={`size-4 ${showSessionTools ? 'rotate-180' : ''}`} />
      </button>
      {/* Header & Quick Presets */}
      <div
        id="terminal-session-tools"
        className={`${showSessionTools ? 'flex' : 'hidden'} shrink-0 flex-col gap-2 sm:flex lg:flex-row lg:items-center lg:justify-between`}
      >
        <div className="flex flex-wrap items-center gap-2">
          <button
            disabled={creating}
            onClick={() => createPreset('shell')}
            className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500 hover:bg-cyan-400 border border-cyan-400 px-3 py-1.5 text-xs font-semibold text-slate-950 shadow-sm shadow-cyan-500/20 disabled:opacity-50"
          >
            <Plus className="h-3.5 w-3.5" />
            {creating ? 'Creating...' : 'New Shell'}
          </button>
          {presets.length > 0 && <span className="hidden sm:block h-5 w-px bg-slate-800" aria-hidden="true" />}
          {presets.map((p) => {
            const cmd = skipPermissions && p.bypassFlag ? `${p.command} ${p.bypassFlag}` : p.command
            return (
              <button
                key={p.prefix}
                disabled={creating}
                onClick={() => createPreset(p.prefix, cmd)}
                title={skipPermissions && p.bypassFlag ? `Launch ${p.label} with ${p.bypassFlag}` : `Launch ${p.label}`}
                className="inline-flex items-center gap-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-2.5 py-1.5 text-xs font-medium text-slate-100 disabled:opacity-50"
              >
                <Plus className={`h-3.5 w-3.5 ${p.color}`} />
                {p.label}
              </button>
            )
          })}
          {presets.some((p) => p.bypassFlag) && (
            <button
              type="button"
              onClick={() => setSkipPermissions((v) => !v)}
              aria-pressed={skipPermissions}
              title="When enabled, launches new agent CLIs with permission prompts skipped (--dangerously-skip-permissions / --dangerously-bypass-approvals-and-sandbox / --yolo)"
              className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition-colors ${
                skipPermissions
                  ? 'bg-amber-500/15 border-amber-500/40 text-amber-200 hover:bg-amber-500/25'
                  : 'bg-slate-900 border-slate-800 text-slate-400 hover:bg-slate-800 hover:text-slate-200'
              }`}
            >
              <ShieldAlert className={`h-3.5 w-3.5 ${skipPermissions ? 'text-amber-300' : 'text-slate-500'}`} />
              Skip permissions
            </button>
          )}
        </div>

        <div className="flex items-center gap-2">
          <input
            name="tmux-session-name"
            autoComplete="off"
            data-1p-ignore="true"
            data-lpignore="true"
            data-form-type="other"
            value={newName}
            onChange={(e) => setNewName(e.target.value)}
            onKeyDown={(e) => e.key === 'Enter' && createCustom()}
            placeholder="Custom session name..."
            className="min-w-0 flex-1 rounded-lg bg-slate-900 border border-slate-800 px-2.5 py-1.5 text-base sm:w-44 sm:flex-none sm:text-xs text-slate-100 placeholder:text-slate-500 focus:outline-none focus:border-cyan-500"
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

      {/* Session picker (narrow screens) */}
      <SessionGroupsPicker
        sessions={sessions}
        activeSession={activeSession}
        onSelectSession={onSelectSession}
        onKillSession={killSession}
      />

      <div className="flex flex-1 min-h-48 gap-3">
        {/* Grouped session list (wide screens) */}
        <SessionGroupsSidebar
          sessions={sessions}
          activeSession={activeSession}
          onSelectSession={onSelectSession}
          onKillSession={killSession}
          onNewShell={() => createPreset('shell')}
          creating={creating}
          onOpenInChat={onOpenThread ? openInChat : undefined}
        />

        {/* Terminal Viewport (always dark surface even in light mode) */}
        <div
          className={
            isFullscreen
              ? 'fixed inset-x-0 top-0 h-[var(--dashboard-height,100dvh)] z-[58] bg-[#050507] flex flex-col overflow-hidden'
              : 'flex-1 min-w-0 min-h-0 rounded-xl bg-[#050507] border border-slate-800/90 flex flex-col overflow-hidden'
          }
        >
          <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5 px-2 py-1 sm:px-3 sm:py-1.5 bg-[#0d0d10] border-b border-[#1a1a20] text-[11px] text-[#9b9ba8]">
            <div className="flex min-w-0 flex-1 basis-32 items-center gap-2">
              {activeSession && renaming ? (
                <div className="flex min-w-0 items-center gap-1">
                  <span className="font-mono text-[#71717e]">tmux:</span>
                  <input
                    autoFocus
                    value={renameDraft}
                    onChange={(e) => setRenameDraft(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.preventDefault()
                        commitRename()
                      } else if (e.key === 'Escape') {
                        setRenaming(false)
                      }
                    }}
                    className="w-40 min-w-0 rounded bg-[#050507] border border-cyan-500/60 px-2 py-0.5 text-base sm:text-[11px] font-mono text-[#f4f4f6] focus:outline-none"
                  />
                  <button
                    onClick={commitRename}
                    className="rounded p-0.5 text-emerald-400 hover:bg-[#1a1a20]"
                    title="Save session name"
                  >
                    <Check className="h-3.5 w-3.5" />
                  </button>
                  <button
                    onClick={() => setRenaming(false)}
                    className="rounded p-0.5 text-[#9b9ba8] hover:bg-[#1a1a20]"
                    title="Cancel rename"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </div>
              ) : (
                <>
                  <span className="font-mono truncate">
                    {activeSession ? `tmux attach -t ${activeSession}` : 'No session selected'}
                  </span>
                  {activeSession && (
                    <button
                      onClick={startRename}
                      className="rounded p-1 text-[#9b9ba8] hover:bg-[#1a1a20] hover:text-[#f4f4f6] transition-colors"
                      title="Rename tmux session"
                      aria-label="Rename tmux session"
                    >
                      <Pencil className="h-3 w-3" />
                    </button>
                  )}
                </>
              )}
            </div>

            <div className="ml-auto flex max-w-full flex-wrap items-center justify-end gap-1.5">
              {copyToast && (
                <span className="inline-flex items-center gap-1 rounded bg-emerald-500/15 border border-emerald-500/35 px-2 py-0.5 text-[10px] font-medium text-emerald-300">
                  <Check className="h-3 w-3" />
                  {copyToast}
                </span>
              )}
              {onOpenThread && activeIsAgent && activeSessionInfo && (
                <button
                  onClick={() => openInChat(activeSessionInfo)}
                  disabled={!!activeChatBlocker || openingChat}
                  data-testid="open-in-chat-header"
                  className="inline-flex items-center gap-1 rounded bg-[#1a1a20] hover:bg-[#292932] px-2 py-0.5 text-[11px] text-[#e5e5ea] transition-colors disabled:cursor-not-allowed disabled:opacity-50 disabled:hover:bg-[#1a1a20]"
                  title={activeChatBlocker ?? 'Open this session in Unified Chat'}
                  aria-label="Open in Unified Chat"
                >
                  <MessageSquare className="h-3 w-3 text-cyan-400" />
                  <span className="hidden md:inline">{openingChat ? 'Opening…' : 'Open in Unified Chat'}</span>
                </button>
              )}
              {activeSession && (
                <>
                  <button
                    onClick={() => (selectModeOpen ? setSelectModeOpen(false) : openSelectMode())}
                    className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] transition-colors border ${
                      selectModeOpen
                        ? 'bg-cyan-500/20 border-cyan-500/40 text-cyan-200'
                        : 'bg-[#1a1a20] hover:bg-[#292932] border-transparent text-[#e5e5ea]'
                    }`}
                    title="Open clean plain-text Select & Copy view (bypasses tmux/CLI mouse capture, joins wrapped lines; Cmd/Ctrl+Shift+S)"
                  >
                    <FileText className="h-3 w-3 text-cyan-400" />
                    <span>{selectModeOpen ? 'Back to Live' : 'Select / Copy'}</span>
                  </button>
                  <button
                    onClick={copySelectionOrScreen}
                    className="inline-flex items-center gap-1 rounded bg-[#1a1a20] hover:bg-[#292932] px-2 py-0.5 text-[11px] text-[#e5e5ea] transition-colors"
                    title={
                      selectionText
                        ? 'Copy current terminal selection (Cmd+C / Ctrl+Shift+C)'
                        : 'Copy recent terminal output (or hold Option/Shift + drag to select directly)'
                    }
                  >
                    <Copy className="h-3 w-3 text-cyan-400" />
                    <span className="hidden md:inline">{selectionText ? 'Copy Selection' : 'Copy Output'}</span>
                  </button>
                </>
              )}
              {status === 'closed' && activeSession && (
                <button
                  onClick={() => setReconnectSeq((n) => n + 1)}
                  className="rounded bg-[#1a1a20] hover:bg-[#292932] px-2 py-0.5 text-[11px] text-cyan-300"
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
                      : 'text-[#71717e]'
                }
              >
                {status}
              </span>
              <button
                onClick={() => setIsFullscreen((v) => !v)}
                className="inline-flex items-center gap-1 rounded bg-[#1a1a20] hover:bg-[#292932] px-2 py-0.5 text-[11px] text-[#e5e5ea] transition-colors"
                title={isFullscreen ? 'Exit fullscreen' : 'Fullscreen terminal'}
                aria-label={isFullscreen ? 'Exit fullscreen' : 'Fullscreen terminal'}
              >
                {isFullscreen ? <Minimize2 className="h-3 w-3" /> : <Maximize2 className="h-3 w-3" />}
                <span className="hidden sm:inline">{isFullscreen ? 'Exit Fullscreen' : 'Fullscreen'}</span>
              </button>
            </div>
          </div>

          {activeSession ? (
            <div className="relative flex-1 min-h-0 w-full overflow-hidden">
              <div ref={containerRef} className="relative h-full w-full overflow-hidden" />

              {/* Floating quick-copy pill whenever user selects text directly (e.g. Option+drag) */}
              {!selectModeOpen && selectionText && (
                <button
                  onClick={() => {
                    copyToClipboard(selectionText, `Copied ${selectionText.length} chars`)
                    termRef.current?.clearSelection()
                    termRef.current?.focus()
                  }}
                  className="absolute top-2.5 right-3 z-20 inline-flex items-center gap-1.5 rounded-lg bg-cyan-500 hover:bg-cyan-400 text-slate-950 px-3 py-1.5 text-xs font-semibold shadow-xl"
                >
                  <Copy className="h-3.5 w-3.5" />
                  Copy Selection ({selectionText.length} chars)
                </button>
              )}

              {/* Clean plain-text Select & Copy overlay (completely bypasses tmux & CLI mouse interception) */}
              {selectModeOpen && (
                <div
                  onKeyDown={(e) => {
                    if (e.key === 'Escape') {
                      setSelectModeOpen(false)
                      termRef.current?.focus()
                    }
                  }}
                  className="absolute inset-0 z-30 flex flex-col bg-[#050507]/98 backdrop-blur-sm"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 bg-[#0d0d10] border-b border-[#1a1a20] text-xs">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-semibold text-cyan-300">Plain-Text Select &amp; Copy</span>
                      <span className="text-[11px] text-[#9b9ba8] hidden sm:inline">
                        Drag freely with mouse/trackpad · Cmd+C · no tmux/TUI mouse capture
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      <div className="relative">
                        <Search className="h-3 w-3 text-[#71717e] absolute left-2 top-1/2 -translate-y-1/2" />
                        <input
                          name="terminal-copy-filter"
                          autoComplete="off"
                          data-1p-ignore="true"
                          data-lpignore="true"
                          data-form-type="other"
                          value={captureQuery}
                          onChange={(e) => setCaptureQuery(e.target.value)}
                          placeholder="Filter lines..."
                          className="w-36 sm:w-44 rounded bg-[#050507] border border-[#27272f] pl-6 pr-2 py-1 text-[11px] text-[#f4f4f6] placeholder:text-[#71717e] focus:outline-none focus:border-cyan-500"
                        />
                      </div>
                      <label className="inline-flex items-center gap-1 text-[11px] text-[#cbcbd4] cursor-pointer px-1.5">
                        <input
                          type="checkbox"
                          checked={joinWrapped}
                          onChange={(e) => {
                            const next = e.target.checked
                            setJoinWrapped(next)
                            loadCaptureOverlay(next)
                          }}
                          className="accent-cyan-400"
                        />
                        Join wraps
                      </label>
                      <button
                        onClick={() => loadCaptureOverlay(joinWrapped)}
                        disabled={captureLoading}
                        className="rounded bg-[#1a1a20] hover:bg-[#292932] px-2 py-1 text-[11px] text-[#e5e5ea]"
                        title="Refresh captured scrollback"
                      >
                        <RefreshCw className={`h-3 w-3 ${captureLoading ? 'animate-spin text-cyan-400' : ''}`} />
                      </button>
                      <button
                        onClick={() => {
                          const sel = window.getSelection()?.toString()
                          const textToCopy =
                            sel ||
                            (captureQuery.trim()
                              ? capturedText
                                  .split('\n')
                                  .filter((ln) => ln.toLowerCase().includes(captureQuery.trim().toLowerCase()))
                                  .join('\n')
                              : capturedText)
                          copyToClipboard(textToCopy, sel ? 'Copied selection' : 'Copied buffer')
                        }}
                        className="inline-flex items-center gap-1 rounded bg-cyan-500/20 hover:bg-cyan-500/30 border border-cyan-500/40 px-2.5 py-1 text-[11px] font-medium text-cyan-200"
                      >
                        <Copy className="h-3 w-3" />
                        Copy
                      </button>
                      <button
                        onClick={() => {
                          setSelectModeOpen(false)
                          termRef.current?.focus()
                        }}
                        className="inline-flex items-center gap-1 rounded bg-[#1a1a20] hover:bg-[#292932] px-2 py-1 text-[11px] text-[#e5e5ea]"
                        title="Return to live terminal (Esc)"
                      >
                        <X className="h-3 w-3" />
                        Close
                      </button>
                    </div>
                  </div>

                  <pre
                    ref={capturePreRef}
                    className="flex-1 overflow-auto p-3.5 font-mono text-[12.5px] leading-relaxed text-[#f4f4f6] select-text whitespace-pre-wrap break-words selection:bg-cyan-500/35 selection:text-white"
                  >
                    {captureLoading && !capturedText
                      ? 'Capturing tmux scrollback...'
                      : captureQuery.trim()
                        ? capturedText
                            .split('\n')
                            .filter((ln) => ln.toLowerCase().includes(captureQuery.trim().toLowerCase()))
                            .join('\n') || '(No matching lines)'
                        : capturedText || '(Terminal buffer is empty)'}
                  </pre>
                </div>
              )}
            </div>
          ) : (
            <div className="flex-1 flex flex-col items-center justify-center gap-3 text-slate-400 p-6 text-center">
              <TerminalIcon className="h-8 w-8 text-slate-600" />
              <div className="text-sm font-medium text-slate-200">Persistent Host Terminal (tmux)</div>
              <p className="text-xs text-slate-400 max-w-md">
                Launch a Shell, Claude CLI, or Codex CLI above. Sessions persist in tmux on your CachyOS host across
                browser reloads and Tailscale switches.
              </p>
            </div>
          )}

          {/* Touch / Mobile Modifier Bar */}
          {activeSession && (
            <div className="flex shrink-0 items-center gap-1.5 overflow-x-auto overscroll-x-contain px-2.5 py-1 sm:py-2 bg-slate-900/90 border-t border-slate-800">
              {MOBILE_KEYS.map((k) => (
                <button
                  key={k.label}
                  onClick={() => sendRaw(k.seq)}
                  className="min-h-10 rounded-md bg-slate-800 hover:bg-slate-700 active:bg-cyan-500/30 border border-slate-700 px-2.5 py-1 text-[11px] font-mono text-slate-200 shrink-0 sm:min-h-0"
                >
                  {k.label}
                </button>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
