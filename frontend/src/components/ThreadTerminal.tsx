import { FitAddon } from '@xterm/addon-fit'
import { WebLinksAddon } from '@xterm/addon-web-links'
import { Terminal as XTerm } from '@xterm/xterm'
import { Loader2, RefreshCw } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { wsUrl } from '../api/client'
import type { AccentColor } from '../types/api'
import { buildXtermTheme, MOBILE_KEYS } from './TerminalView'
import { TEXT_SIZE_EVENT, terminalFontSize } from '../utils/textSize'

const ACCENTS: AccentColor[] = ['green', 'orange', 'purple', 'cyan']

function currentAccent(): AccentColor {
  const a = document.documentElement.dataset.accent as AccentColor | undefined
  return a && ACCENTS.includes(a) ? a : 'green'
}

/**
 * A chat thread's tmux session, shown inside the chat view. It attaches to the same session the
 * Terminal page would, so switching between chat and terminal never moves or restarts the agent.
 */
export function ThreadTerminal({ sessionName, autoFocus = true }: { sessionName: string; autoFocus?: boolean }) {
  const hostRef = useRef<HTMLDivElement | null>(null)
  const socketRef = useRef<WebSocket | null>(null)
  const termRef = useRef<XTerm | null>(null)
  const [status, setStatus] = useState<'connecting' | 'connected' | 'closed'>('connecting')
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    const host = hostRef.current
    if (!host) return
    setStatus('connecting')
    const term = new XTerm({
      cursorBlink: true,
      fontSize: terminalFontSize(),
      fontFamily: 'JetBrains Mono, Fira Code, ui-monospace, SFMono-Regular, Menlo, monospace',
      theme: buildXtermTheme(currentAccent()),
      scrollback: 10000,
      macOptionClickForcesSelection: true,
      rightClickSelectsWord: true,
    })
    const fit = new FitAddon()
    term.loadAddon(fit)
    term.loadAddon(new WebLinksAddon())
    term.open(host)
    try {
      fit.fit()
    } catch {
      // not laid out yet
    }
    // OSC 52: let the agent's TUI copy to the browser clipboard.
    const osc52 = term.parser.registerOscHandler(52, (data) => {
      const b64 = data.slice(data.indexOf(';') + 1).trim()
      if (!b64 || b64 === '?') return false
      try {
        const text = new TextDecoder().decode(Uint8Array.from(atob(b64), (c) => c.charCodeAt(0)))
        void navigator.clipboard?.writeText(text)
      } catch {
        // invalid base64
      }
      return true
    })

    const socket = new WebSocket(
      wsUrl(`/ws/terminal/${encodeURIComponent(sessionName)}?rows=${term.rows}&cols=${term.cols}`),
    )
    socketRef.current = socket
    termRef.current = term
    const sendResize = () => {
      if (socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: 'resize', rows: term.rows, cols: term.cols }))
      }
    }
    socket.onopen = () => {
      setStatus('connected')
      try {
        fit.fit()
      } catch {
        // ignore
      }
      sendResize()
    }
    socket.onmessage = (evt) => term.write(String(evt.data))
    socket.onclose = () => setStatus('closed')
    const input = term.onData((data) => {
      if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: 'input', data }))
    })
    const obs = new ResizeObserver(() => {
      const { rows, cols } = term
      try {
        fit.fit()
      } catch {
        return
      }
      if (rows !== term.rows || cols !== term.cols) sendResize()
    })
    obs.observe(host)
    // Text size changed in the theme switcher (touch screens): resize the font and refit.
    const onTextSize = () => {
      term.options.fontSize = terminalFontSize()
      try {
        fit.fit()
      } catch {
        return
      }
      sendResize()
    }
    window.addEventListener(TEXT_SIZE_EVENT, onTextSize)
    if (autoFocus && !window.matchMedia('(pointer: coarse)').matches) term.focus()

    return () => {
      obs.disconnect()
      window.removeEventListener(TEXT_SIZE_EVENT, onTextSize)
      socket.onopen = socket.onmessage = socket.onclose = null
      socket.close()
      input.dispose()
      osc52.dispose()
      // After the zero-delay timer xterm queues in open() (Viewport.syncScrollArea): disposing
      // first makes it throw "reading 'dimensions'" (React StrictMode mounts, unmounts at once).
      window.setTimeout(() => term.dispose(), 0)
      socketRef.current = null
      termRef.current = null
    }
  }, [sessionName, attempt])

  const sendRaw = (seq: string) => {
    const socket = socketRef.current
    if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: 'input', data: seq }))
    termRef.current?.focus()
  }

  return (
    <div className="flex h-full min-h-0 flex-col bg-[#050507]">
      <div className="relative min-h-0 flex-1 p-1.5">
        <div ref={hostRef} className="absolute inset-1.5" aria-label={`Terminal: ${sessionName}`} />
        {status !== 'connected' && (
          <div className="absolute inset-x-0 top-3 z-10 flex justify-center">
            {status === 'connecting' ? (
              <span className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-950/90 px-3 py-1.5 text-xs text-slate-300">
                <Loader2 className="h-3.5 w-3.5 animate-spin text-cyan-400" />
                Connecting to the terminal...
              </span>
            ) : (
              <button
                type="button"
                onClick={() => setAttempt((n) => n + 1)}
                className="inline-flex items-center gap-1.5 rounded-lg border border-amber-500/40 bg-slate-950/90 px-3 py-1.5 text-xs text-amber-200 hover:bg-slate-900"
              >
                <RefreshCw className="h-3.5 w-3.5" />
                Disconnected (the session is still running). Reconnect
              </button>
            )}
          </div>
        )}
      </div>
      <div className="flex shrink-0 items-center gap-1.5 overflow-x-auto overscroll-x-contain border-t border-slate-800 bg-slate-900/90 px-2.5 py-1 sm:hidden">
        {MOBILE_KEYS.map((k) => (
          <button
            key={k.label}
            type="button"
            onClick={() => sendRaw(k.seq)}
            className="min-h-10 shrink-0 rounded-md border border-slate-700 bg-slate-800 px-2.5 py-1 font-mono text-[11px] text-slate-200 hover:bg-slate-700 active:bg-cyan-500/30"
          >
            {k.label}
          </button>
        ))}
      </div>
    </div>
  )
}
