import { AlertTriangle, ExternalLink, Monitor, RefreshCw, Smartphone, Tablet, Terminal, Trash2 } from 'lucide-react'
import { useEffect, useId, useMemo, useRef, useState } from 'react'
import type { ArtifactKind } from '../types/api'

type ViewportPreset = 'full' | 'tablet' | 'mobile'

interface ConsoleEntry {
  id: number
  level: 'error' | 'warn' | 'log'
  message: string
  time: string
}

interface ArtifactPreviewProps {
  kind: ArtifactKind
  entrypoint: string
  files: Record<string, string>
  fullPageUrl?: string
  fullPageTitle?: string
}

function normalizeRel(raw: string): string {
  return raw.trim().replace(/^\.\//, '')
}

function escapeCloseTag(content: string, tag: 'script' | 'style'): string {
  const re = new RegExp(`</${tag}`, 'gi')
  return content.replace(re, `<\\/${tag}`)
}

function buildConsoleBridgeScript(channelId: string): string {
  const safeId = JSON.stringify(channelId)
  return `<script>
(function(){
  var cid = ${safeId};
  function send(level, args) {
    try {
      var msg = Array.prototype.slice.call(args).map(function(a) {
        if (a instanceof Error) return a.stack || a.message;
        if (typeof a === 'object' && a !== null) {
          try { return JSON.stringify(a); } catch (_) { return String(a); }
        }
        return String(a);
      }).join(' ');
      window.parent.postMessage({ __aodArtifact: true, channelId: cid, level: level, message: msg }, '*');
    } catch (_) {}
  }
  ['error', 'warn', 'log'].forEach(function(lvl) {
    var orig = console[lvl];
    console[lvl] = function() {
      send(lvl, arguments);
      if (orig) return orig.apply(console, arguments);
    };
  });
  window.addEventListener('error', function(e) {
    send('error', [e.message + (e.lineno ? ' (line ' + e.lineno + ')' : '')]);
  });
  window.addEventListener('unhandledrejection', function(e) {
    send('error', ['Unhandled promise rejection:', e.reason]);
  });
})();
</script>`
}

/**
 * Content-Security-Policy for every preview. The sandbox (no allow-same-origin) keeps artifact
 * scripts away from the dashboard's DOM and storage; this keeps them from making requests at
 * all (fetch/XHR/WebSocket/EventSource: connect-src 'none'), from loading other frames, and from
 * submitting forms. Inline scripts and styles, data:/blob: assets and https images/fonts work.
 */
export const PREVIEW_CSP =
  "default-src 'none'; script-src 'unsafe-inline' blob: data:; style-src 'unsafe-inline' data:; " +
  "img-src data: blob: https:; font-src data: https:; media-src data: blob:; connect-src 'none'; " +
  "frame-src 'none'; worker-src 'none'; form-action 'none'; base-uri 'none'"

/** The policy goes first, before any artifact markup (a <meta> before <html> lands in the
 * implicit <head>), so nothing in the artifact can run ahead of it. */
export function withCsp(doc: string): string {
  const body = doc.replace(/^\s*<!doctype[^>]*>/i, '')
  return `<!doctype html><meta http-equiv="Content-Security-Policy" content="${PREVIEW_CSP}">\n${body}`
}

function buildSrcDocInner(
  kind: ArtifactKind,
  entrypoint: string,
  files: Record<string, string>,
  channelId: string,
): string {
  const entryContent = files[entrypoint] ?? Object.values(files)[0] ?? ''
  const bridge = buildConsoleBridgeScript(channelId)

  if (kind === 'svg') {
    return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
${bridge}
<style>
  html, body { margin: 0; padding: 0; width: 100%; height: 100%; background: #090d16; color: #e2e8f0; display: grid; place-items: center; overflow: auto; }
  svg { max-width: 100%; max-height: 100%; }
</style>
</head>
<body>
${entryContent}
</body>
</html>`
  }

  // Inline local relative stylesheets and scripts from the artifact's files map
  let html = entryContent
  html = html.replace(
    /<link\b[^>]*rel=["']stylesheet["'][^>]*href=["']([^"']+)["'][^>]*\/?>/gi,
    (match, href: string) => {
      if (/^(https?:)?\/\//i.test(href) || href.startsWith('data:')) return match
      const key = normalizeRel(href)
      if (key in files) {
        return `<style data-artifact-file="${key}">\n${escapeCloseTag(files[key], 'style')}\n</style>`
      }
      return match
    },
  )
  html = html.replace(
    /<script\b([^>]*)src=["']([^"']+)["']([^>]*)><\/script>/gi,
    (match, before: string, src: string, after: string) => {
      if (/^(https?:)?\/\//i.test(src) || src.startsWith('data:')) return match
      const key = normalizeRel(src)
      if (key in files) {
        const attrs = `${before} ${after}`.trim()
        return `<script ${attrs} data-artifact-file="${key}">\n${escapeCloseTag(files[key], 'script')}\n</script>`
      }
      return match
    },
  )

  if (/<head\b[^>]*>/i.test(html)) {
    return html.replace(/<head\b[^>]*>/i, (m) => `${m}\n${bridge}`)
  }
  if (/<html\b[^>]*>/i.test(html)) {
    return html.replace(/<html\b[^>]*>/i, (m) => `${m}\n<head>${bridge}</head>`)
  }
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
${bridge}
</head>
<body>
${html}
</body>
</html>`
}

export function ArtifactPreview({ kind, entrypoint, files, fullPageUrl, fullPageTitle }: ArtifactPreviewProps) {
  const channelId = useId()
  const iframeRef = useRef<HTMLIFrameElement>(null)
  const [viewport, setViewport] = useState<ViewportPreset>('full')
  const [reloadNonce, setReloadNonce] = useState(0)
  const [logs, setLogs] = useState<ConsoleEntry[]>([])
  const [consoleOpen, setConsoleOpen] = useState(false)
  const logSeq = useRef(0)

  const srcDoc = useMemo(
    () => withCsp(buildSrcDocInner(kind, entrypoint, files, channelId)),
    [kind, entrypoint, files, channelId],
  )

  useEffect(() => {
    setLogs([])
  }, [srcDoc, reloadNonce])

  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      if (event.source !== iframeRef.current?.contentWindow) return
      const data = event.data
      if (!data || data.__aodArtifact !== true || data.channelId !== channelId) return
      const level: ConsoleEntry['level'] =
        data.level === 'error' || data.level === 'warn' ? data.level : 'log'
      const message = String(data.message ?? '')
      logSeq.current += 1
      const time = new Date().toLocaleTimeString([], { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' })
      setLogs((prev) => [...prev.slice(-99), { id: logSeq.current, level, message, time }])
      if (level === 'error') setConsoleOpen(true)
    }
    window.addEventListener('message', onMessage)
    return () => window.removeEventListener('message', onMessage)
  }, [channelId])

  const errorCount = logs.filter((l) => l.level === 'error').length
  const frameWidth =
    viewport === 'mobile' ? 'w-[390px] max-w-full' : viewport === 'tablet' ? 'w-[768px] max-w-full' : 'w-full'

  return (
    <div className="flex h-full min-h-0 flex-col bg-slate-950">
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-slate-800/80 bg-slate-900/60 px-3 py-1.5 text-xs">
        <div className="flex items-center gap-1">
          {(
            [
              { id: 'full', label: 'Full', icon: Monitor },
              { id: 'tablet', label: 'Tablet', icon: Tablet },
              { id: 'mobile', label: 'Mobile', icon: Smartphone },
            ] as const
          ).map((item) => {
            const Icon = item.icon
            const active = viewport === item.id
            return (
              <button
                key={item.id}
                onClick={() => setViewport(item.id)}
                title={`${item.label} viewport`}
                className={`inline-flex items-center gap-1 rounded px-2 py-1 text-[11px] font-medium transition-colors ${
                  active ? 'bg-cyan-500/20 text-cyan-200' : 'text-slate-400 hover:bg-slate-800 hover:text-slate-200'
                }`}
              >
                <Icon className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">{item.label}</span>
              </button>
            )
          })}
        </div>

        <div className="flex items-center gap-1.5">
          <span
            className="hidden sm:inline-flex items-center rounded bg-slate-800/80 px-1.5 py-0.5 font-mono text-[10px] text-slate-400"
            title="Sandboxed iframe (allow-scripts only, no same-origin access)"
          >
            sandboxed
          </span>
          <button
            onClick={() => setConsoleOpen((v) => !v)}
            className={`inline-flex items-center gap-1 rounded px-2 py-1 text-[11px] font-medium transition-colors ${
              errorCount > 0
                ? 'bg-rose-500/20 text-rose-300'
                : consoleOpen
                  ? 'bg-slate-800 text-slate-100'
                  : 'text-slate-400 hover:bg-slate-800 hover:text-slate-200'
            }`}
            title="Toggle sandbox console"
          >
            {errorCount > 0 ? <AlertTriangle className="h-3.5 w-3.5" /> : <Terminal className="h-3.5 w-3.5" />}
            <span>Console</span>
            {logs.length > 0 && (
              <span className="rounded-full bg-slate-950/80 px-1.5 text-[10px] tabular-nums">{logs.length}</span>
            )}
          </button>
          <button
            onClick={() => setReloadNonce((n) => n + 1)}
            className="inline-flex items-center gap-1 rounded px-2 py-1 text-[11px] text-slate-300 hover:bg-slate-800"
            title="Reload preview"
          >
            <RefreshCw className="h-3.5 w-3.5" />
          </button>
          {fullPageUrl && (
            <a
              href={fullPageUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 rounded bg-cyan-500/15 border border-cyan-500/30 px-2 py-1 text-[11px] font-medium text-cyan-200 hover:bg-cyan-500/25 transition-colors"
              title={fullPageTitle ?? 'Open full screen in its own webpage'}
            >
              <ExternalLink className="h-3.5 w-3.5" />
              <span className="hidden sm:inline">Open page</span>
            </a>
          )}
        </div>
      </div>

      <div className="relative flex min-h-0 flex-1 justify-center overflow-auto bg-[#070a11] p-2">
        {/* Strictly omit allow-same-origin so artifact scripts cannot access dashboard cookies or DOM */}
        <iframe
          key={reloadNonce}
          ref={iframeRef}
          title={`Artifact preview (${entrypoint})`}
          sandbox="allow-scripts"
          srcDoc={srcDoc}
          className={`${frameWidth} h-full min-h-[320px] rounded-lg border border-slate-800 bg-white shadow-lg`}
        />
      </div>

      {consoleOpen && (
        <div className="flex max-h-44 shrink-0 flex-col border-t border-slate-800 bg-[#05070c]">
          <div className="flex items-center justify-between border-b border-slate-800/80 px-3 py-1 text-[11px] text-slate-400">
            <span className="font-mono uppercase tracking-wider">Sandbox Console ({logs.length})</span>
            <button
              onClick={() => setLogs([])}
              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-slate-400 hover:bg-slate-800 hover:text-slate-200"
            >
              <Trash2 className="h-3 w-3" />
              Clear
            </button>
          </div>
          <div className="flex-1 overflow-y-auto p-2 font-mono text-[11px] space-y-1">
            {logs.length === 0 ? (
              <div className="text-slate-500">No console output yet.</div>
            ) : (
              logs.map((entry) => (
                <div
                  key={entry.id}
                  className={`flex gap-2 rounded px-1.5 py-0.5 ${
                    entry.level === 'error'
                      ? 'bg-rose-500/10 text-rose-300'
                      : entry.level === 'warn'
                        ? 'bg-amber-500/10 text-amber-300'
                        : 'text-slate-300'
                  }`}
                >
                  <span className="shrink-0 text-slate-500">{entry.time}</span>
                  <span className="shrink-0 uppercase text-[10px] opacity-80">{entry.level}</span>
                  <span className="min-w-0 whitespace-pre-wrap break-all">{entry.message}</span>
                </div>
              ))
            )}
          </div>
        </div>
      )}
    </div>
  )
}
