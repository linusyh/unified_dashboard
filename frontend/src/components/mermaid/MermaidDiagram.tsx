import { Check, Code2, Copy, Download, Loader2, Maximize2, Network, X } from 'lucide-react'
import {
  Component,
  memo,
  useCallback,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type ErrorInfo,
  type ReactNode,
} from 'react'
import { createPortal } from 'react-dom'
import { CodeBlock, copyText } from '../CodeBlock'
import {
  diagramBackground,
  getThemeKey,
  peekCached,
  renderMermaid,
  subscribeTheme,
  toStandaloneSvg,
  type MermaidResult,
} from './mermaidRenderer'

/** Wait this long after the last change before rendering while the message is still streaming. */
const STREAMING_DEBOUNCE_MS = 450

const BTN =
  'inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-slate-300 hover:bg-slate-800 hover:text-slate-100 ' +
  'focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-cyan-500 disabled:opacity-40 disabled:pointer-events-none'

function useThemeKey() {
  return useSyncExternalStore(subscribeTheme, getThemeKey, () => 'dark:green')
}

function hashCode(s: string): string {
  let h = 0
  for (let i = 0; i < s.length; i++) h = (Math.imul(31, h) + s.charCodeAt(i)) | 0
  return (h >>> 0).toString(36)
}

function FullscreenDiagram({ svg, themeKey, onClose }: { svg: string; themeKey: string; onClose: () => void }) {
  const closeRef = useRef<HTMLButtonElement | null>(null)
  const [url, setUrl] = useState<string | null>(null)
  const background = diagramBackground(themeKey)

  useEffect(() => {
    // Render via <img> from a blob: isolated from the page (no duplicate ids, no script), and scales to fit.
    let objectUrl: string | null = null
    try {
      const { xml } = toStandaloneSvg(svg, background)
      objectUrl = URL.createObjectURL(new Blob([xml], { type: 'image/svg+xml' }))
      setUrl(objectUrl)
    } catch {
      setUrl(null)
    }
    return () => {
      if (objectUrl) URL.revokeObjectURL(objectUrl)
    }
  }, [svg, background])

  useEffect(() => {
    const previouslyFocused = document.activeElement as HTMLElement | null
    closeRef.current?.focus()
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        onClose()
      }
    }
    document.addEventListener('keydown', onKey, true)
    return () => {
      document.removeEventListener('keydown', onKey, true)
      previouslyFocused?.focus?.()
    }
  }, [onClose])

  return createPortal(
    <div className="fixed inset-0 z-[60] flex items-center justify-center p-3 sm:p-6" data-mermaid-fullscreen="true">
      <div className="fixed inset-0 bg-black/75" onClick={onClose} aria-hidden="true" />
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Diagram full-screen view"
        className="relative z-10 flex h-full w-full max-w-[96vw] flex-col overflow-hidden rounded-xl border border-slate-700 bg-slate-950 shadow-2xl"
      >
        <div className="flex items-center justify-between gap-2 border-b border-slate-800/80 bg-slate-900/70 px-3 py-2 text-[11px] font-mono text-slate-400">
          <span className="uppercase tracking-wider">mermaid diagram</span>
          <button ref={closeRef} onClick={onClose} className={BTN} aria-label="Close full-screen view (Escape)" title="Close (Esc)">
            <X className="h-3.5 w-3.5" />
            Close
          </button>
        </div>
        <div className="min-h-0 flex-1 p-3 sm:p-5" style={{ background }}>
          {url ? (
            <img src={url} alt="Mermaid diagram" className="h-full w-full object-contain" draggable={false} />
          ) : (
            <div className="text-xs text-slate-400">Couldn't prepare the full-screen view.</div>
          )}
        </div>
      </div>
    </div>,
    document.body,
  )
}

function MermaidDiagramInner({ code, streaming }: { code: string; streaming: boolean }) {
  const themeKey = useThemeKey()
  const [result, setResult] = useState<{ themeKey: string; code: string; value: MermaidResult } | null>(() => {
    const hit = peekCached(themeKey, code)
    return hit ? { themeKey, code, value: hit } : null
  })
  const [view, setView] = useState<'diagram' | 'source'>('diagram')
  const [copied, setCopied] = useState(false)
  const [fullscreen, setFullscreen] = useState(false)
  const streamingRef = useRef(streaming)
  streamingRef.current = streaming

  useEffect(() => {
    const hit = peekCached(themeKey, code)
    if (hit) {
      setResult((cur) => (cur && cur.themeKey === themeKey && cur.code === code ? cur : { themeKey, code, value: hit }))
      return
    }
    let cancelled = false
    const delay = streamingRef.current ? STREAMING_DEBOUNCE_MS : 0
    const timer = window.setTimeout(() => {
      void renderMermaid(code, themeKey).then((value) => {
        if (!cancelled) setResult({ themeKey, code, value })
      })
    }, delay)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [code, themeKey])

  const closeFullscreen = useCallback(() => setFullscreen(false), [])

  // Keep showing the previous theme's SVG while the new theme renders (avoids flicker); a stale result
  // for different source is not shown.
  const current = result && result.code === code ? result.value : undefined
  const svg = current?.svg
  const pending = !current || result?.themeKey !== themeKey

  if (current?.error) {
    return (
      <CodeBlock
        language="mermaid"
        code={code}
        footer={
          <div className="border-t border-slate-800 bg-[#0d0d10] px-3 py-1.5 text-[11px] text-[#9b9ba8]" role="note">
            Couldn't render diagram: {current.error}
          </div>
        }
      />
    )
  }

  const handleCopy = () => {
    void copyText(code).then((ok) => {
      if (!ok) return
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1600)
    })
  }

  const handleDownload = () => {
    if (!svg) return
    try {
      const { xml } = toStandaloneSvg(svg, diagramBackground(themeKey))
      const href = URL.createObjectURL(new Blob([xml], { type: 'image/svg+xml' }))
      const a = document.createElement('a')
      a.href = href
      a.download = `diagram-${hashCode(code)}.svg`
      document.body.appendChild(a)
      a.click()
      a.remove()
      window.setTimeout(() => URL.revokeObjectURL(href), 1000)
    } catch {
      /* ignore: nothing to download */
    }
  }

  const showSource = view === 'source' || !svg

  return (
    <div className="my-2.5 max-w-full overflow-hidden rounded-lg border border-slate-800 bg-slate-950" data-mermaid-diagram="true">
      <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1 border-b border-slate-800 bg-slate-900 px-3 py-1.5 text-[10px] font-mono text-slate-400">
        <span className="inline-flex items-center gap-1.5 uppercase tracking-wider">
          mermaid
          {pending && <Loader2 className="h-3 w-3 animate-spin text-cyan-400" aria-label="Rendering diagram" />}
        </span>
        <div className="flex flex-wrap items-center gap-1" role="toolbar" aria-label="Diagram actions">
          <div className="inline-flex overflow-hidden rounded border border-slate-800" role="group" aria-label="View">
            <button
              type="button"
              onClick={() => setView('diagram')}
              aria-pressed={view === 'diagram'}
              disabled={!svg}
              title="Show rendered diagram"
              aria-label="Show rendered diagram"
              className={`${BTN} rounded-none ${view === 'diagram' ? 'bg-slate-800 text-slate-100' : ''}`}
            >
              <Network className="h-3 w-3" />
              <span className="hidden sm:inline">Diagram</span>
            </button>
            <button
              type="button"
              onClick={() => setView('source')}
              aria-pressed={view === 'source'}
              title="Show raw source text"
              aria-label="Show raw source text"
              className={`${BTN} rounded-none border-l border-slate-800 ${view === 'source' ? 'bg-slate-800 text-slate-100' : ''}`}
            >
              <Code2 className="h-3 w-3" />
              <span className="hidden sm:inline">Source</span>
            </button>
          </div>
          <button type="button" onClick={handleCopy} className={BTN} title="Copy diagram source" aria-label="Copy diagram source">
            {copied ? <Check className="h-3 w-3 text-emerald-400" /> : <Copy className="h-3 w-3" />}
            <span className="hidden sm:inline">{copied ? 'Copied' : 'Copy'}</span>
          </button>
          <button
            type="button"
            onClick={() => setFullscreen(true)}
            disabled={!svg}
            className={BTN}
            title="Full-screen view"
            aria-label="Open diagram full-screen"
          >
            <Maximize2 className="h-3 w-3" />
          </button>
          <button
            type="button"
            onClick={handleDownload}
            disabled={!svg}
            className={BTN}
            title="Download SVG"
            aria-label="Download diagram as SVG"
          >
            <Download className="h-3 w-3" />
          </button>
        </div>
      </div>
      {showSource ? (
        <pre className="max-w-full overflow-x-auto p-3 font-mono text-xs leading-relaxed text-slate-100">
          <code>{code}</code>
        </pre>
      ) : (
        <div
          className="max-w-full overflow-x-auto p-3"
          // SVG produced by mermaid (securityLevel:'strict') and re-sanitized with DOMPurify.
          dangerouslySetInnerHTML={{ __html: svg }}
        />
      )}
      {fullscreen && svg && <FullscreenDiagram svg={svg} themeKey={themeKey} onClose={closeFullscreen} />}
    </div>
  )
}

/** Last-resort guard: nothing thrown while rendering a diagram may escape into the chat. */
class DiagramErrorBoundary extends Component<{ code: string; children: ReactNode }, { error: string | null }> {
  state = { error: null as string | null }
  static getDerivedStateFromError(err: unknown) {
    return { error: err instanceof Error ? err.message : String(err) }
  }
  componentDidCatch(_err: unknown, _info: ErrorInfo) {}
  componentDidUpdate(prev: { code: string }) {
    if (prev.code !== this.props.code && this.state.error) this.setState({ error: null })
  }
  render() {
    if (this.state.error) {
      return (
        <CodeBlock
          language="mermaid"
          code={this.props.code}
          footer={
            <div className="border-t border-slate-800 bg-[#0d0d10] px-3 py-1.5 text-[11px] text-[#9b9ba8]" role="note">
              Couldn't render diagram: {this.state.error}
            </div>
          }
        />
      )
    }
    return this.props.children
  }
}

export const MermaidDiagram = memo(function MermaidDiagram({ code, streaming }: { code: string; streaming: boolean }) {
  return (
    <DiagramErrorBoundary code={code}>
      <MermaidDiagramInner code={code} streaming={streaming} />
    </DiagramErrorBoundary>
  )
})
