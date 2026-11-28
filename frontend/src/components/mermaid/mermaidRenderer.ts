/**
 * Lazy, serialized, cached Mermaid rendering.
 *
 * - `mermaid` (and DOMPurify) are only fetched via dynamic import() the first time a diagram renders,
 *   so they live in their own chunks and never weigh on the main bundle.
 * - Mermaid keeps global config, so renders run one at a time through a promise queue.
 * - Results (SVG or error) are cached per theme + source so remounts / list re-renders are free.
 */
import type { Mermaid, MermaidConfig } from 'mermaid'

export type MermaidResult = { svg: string; error?: undefined } | { svg?: undefined; error: string }

/* ------------------------------------------------------------------ theme */

/** Theme key derived from the attributes App.tsx sets on <html> (data-theme / data-accent). */
export function getThemeKey(): string {
  const d = document.documentElement.dataset
  return `${d.theme === 'light' ? 'light' : 'dark'}:${d.accent ?? 'green'}`
}

const themeListeners = new Set<() => void>()
let themeObserver: MutationObserver | null = null

export function subscribeTheme(cb: () => void): () => void {
  themeListeners.add(cb)
  if (!themeObserver) {
    themeObserver = new MutationObserver(() => themeListeners.forEach((l) => l()))
    themeObserver.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['data-theme', 'data-accent'],
    })
  }
  return () => {
    themeListeners.delete(cb)
    if (themeListeners.size === 0 && themeObserver) {
      themeObserver.disconnect()
      themeObserver = null
    }
  }
}

function isLight(themeKey: string) {
  return themeKey.startsWith('light')
}

/** Read an app color token (hex) from :root, falling back when unset or not hex (mermaid needs hex/rgb). */
function token(name: string, fallback: string): string {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return /^#[0-9a-f]{3,8}$/i.test(v) ? v : fallback
}

/** Background used behind diagrams (also baked into downloaded / full-screen SVGs). */
export function diagramBackground(themeKey: string): string {
  return token('--color-slate-950', isLight(themeKey) ? '#f7f7f8' : '#050507')
}

function themeVariables(themeKey: string): Record<string, string | boolean> {
  const light = isLight(themeKey)
  const bg = diagramBackground(themeKey)
  const surface = token('--color-slate-900', light ? '#ffffff' : '#0d0d10')
  const raised = token('--color-slate-800', light ? '#e4e4e7' : '#1a1a20')
  const edge = token('--color-slate-700', light ? '#d4d4d8' : '#292932')
  const muted = token('--color-slate-400', light ? '#52525b' : '#9b9ba8')
  const soft = token('--color-slate-300', light ? '#3f3f46' : '#cbcbd4')
  const text = token('--color-slate-100', light ? '#09090b' : '#f4f4f6')
  const accent = token('--color-cyan-500', light ? '#15803d' : '#22c55e')
  const accentFill = token('--color-cyan-950', light ? '#dcfce7' : '#052e16')
  const fontFamily = getComputedStyle(document.body).fontFamily || 'ui-sans-serif, system-ui, sans-serif'

  return {
    darkMode: !light,
    background: bg,
    fontFamily,
    fontSize: '14px',
    primaryColor: accentFill,
    primaryTextColor: text,
    primaryBorderColor: accent,
    secondaryColor: raised,
    secondaryTextColor: text,
    secondaryBorderColor: muted,
    tertiaryColor: surface,
    tertiaryTextColor: text,
    tertiaryBorderColor: edge,
    lineColor: muted,
    textColor: text,
    mainBkg: accentFill,
    nodeBorder: accent,
    nodeTextColor: text,
    clusterBkg: surface,
    clusterBorder: edge,
    titleColor: text,
    edgeLabelBackground: raised,
    // sequence diagrams
    actorBkg: accentFill,
    actorBorder: accent,
    actorTextColor: text,
    actorLineColor: muted,
    signalColor: soft,
    signalTextColor: text,
    labelBoxBkgColor: raised,
    labelBoxBorderColor: edge,
    labelTextColor: text,
    loopTextColor: text,
    noteBkgColor: raised,
    noteBorderColor: edge,
    noteTextColor: text,
    activationBkgColor: raised,
    activationBorderColor: accent,
    sequenceNumberColor: bg,
  }
}

/* ------------------------------------------------------------------ mermaid loader */

type Libs = { mermaid: Mermaid; purify: typeof import('dompurify').default }
let libsPromise: Promise<Libs> | null = null
let appliedThemeKey: string | null = null

function loadLibs(): Promise<Libs> {
  if (!libsPromise) {
    libsPromise = Promise.all([import('mermaid'), import('dompurify')]).then(([m, p]) => ({
      mermaid: m.default,
      purify: p.default,
    }))
    libsPromise.catch(() => {
      libsPromise = null // allow a retry after a transient chunk-load failure
    })
  }
  return libsPromise
}

function baseConfig(themeKey: string): MermaidConfig {
  return {
    startOnLoad: false,
    securityLevel: 'strict',
    suppressErrorRendering: true, // never let mermaid inject its "bomb" error SVG into the page
    theme: 'base',
    themeVariables: themeVariables(themeKey),
    flowchart: { htmlLabels: true, useMaxWidth: true },
    sequence: { useMaxWidth: true },
  }
}

/**
 * Mermaid is initialized once on first use. Its config is global, so when the app theme changes it is
 * re-initialized with the same safe base config (startOnLoad:false, securityLevel:'strict') plus the
 * new theme variables. This only ever happens inside the serialized queue, never mid-render.
 */
function ensureConfigured(mermaid: Mermaid, themeKey: string) {
  if (appliedThemeKey === themeKey) return
  mermaid.initialize(baseConfig(themeKey))
  appliedThemeKey = themeKey
}

/* ------------------------------------------------------------------ queue + cache */

let queue: Promise<unknown> = Promise.resolve()
function enqueue<T>(job: () => Promise<T>): Promise<T> {
  const run = queue.then(job, job)
  queue = run.catch(() => undefined)
  return run
}

const CACHE_LIMIT = 120
const cache = new Map<string, MermaidResult>()

function cacheKey(themeKey: string, code: string) {
  return `${themeKey}\u0000${code}`
}

export function peekCached(themeKey: string, code: string): MermaidResult | undefined {
  return cache.get(cacheKey(themeKey, code))
}

function remember(key: string, value: MermaidResult) {
  cache.delete(key)
  cache.set(key, value)
  while (cache.size > CACHE_LIMIT) {
    const oldest = cache.keys().next().value
    if (oldest === undefined) break
    cache.delete(oldest)
  }
}

let idSeq = 0
const idSalt = Math.random().toString(36).slice(2, 8)

function errorMessage(err: unknown): string {
  const raw =
    err && typeof err === 'object' && 'message' in err ? String((err as { message: unknown }).message) : String(err)
  const compact = raw.replace(/\s+\n/g, '\n').trim()
  const lines = compact.split('\n').filter(Boolean)
  const msg = lines.slice(0, 4).join(' ').replace(/\s+/g, ' ')
  return msg.length > 280 ? `${msg.slice(0, 277)}...` : msg || 'Unknown error'
}

/** Remove any temporary nodes mermaid may have left in <body> for this render id. */
function cleanupTempNodes(id: string) {
  for (const sel of [`d${id}`, `i${id}`, id]) {
    const el = document.getElementById(sel)
    if (el && !el.closest('[data-mermaid-diagram]')) el.remove()
  }
}

/**
 * Sanitize mermaid's SVG (defense in depth on top of securityLevel:'strict') and adjust sizing so that
 * diagrams shrink to fit only down to 75% of natural width; wider ones scroll inside their container.
 */
function sanitizeSvg(purify: Libs['purify'], svg: string): string {
  const frag = purify.sanitize(svg, {
    USE_PROFILES: { svg: true, svgFilters: true, html: true },
    ADD_TAGS: ['foreignObject'],
    // Mermaid's htmlLabels put (sanitized) HTML inside <foreignObject>; allow it there only.
    HTML_INTEGRATION_POINTS: { foreignobject: true, 'annotation-xml': true },
    RETURN_DOM_FRAGMENT: true,
  }) as DocumentFragment
  const el = frag.querySelector('svg')
  if (!el) throw new Error('Renderer produced no SVG')
  const vb = el.getAttribute('viewBox')?.split(/[\s,]+/).map(Number)
  const natural = vb && vb.length === 4 && vb[2] > 0 ? vb[2] : NaN
  if (Number.isFinite(natural)) {
    el.setAttribute('width', '100%')
    el.removeAttribute('height')
    el.style.maxWidth = `${Math.ceil(natural)}px`
    el.style.minWidth = `${Math.ceil(natural * 0.75)}px`
  }
  el.style.height = 'auto'
  el.style.display = 'block'
  el.style.margin = '0 auto'
  el.style.backgroundColor = 'transparent'
  const holder = document.createElement('div')
  holder.appendChild(el)
  return holder.innerHTML
}

/** Render a diagram. Never rejects: failures resolve to `{ error }`. */
export function renderMermaid(code: string, themeKey: string): Promise<MermaidResult> {
  const key = cacheKey(themeKey, code)
  const hit = cache.get(key)
  if (hit) return Promise.resolve(hit)

  return enqueue(async () => {
    const again = cache.get(key)
    if (again) return again
    const id = `aod-mmd-${idSalt}-${++idSeq}`
    let libs: Libs
    try {
      libs = await loadLibs()
    } catch (err) {
      // Chunk-load failure (e.g. network): report it but don't cache, so a later render can retry.
      return { error: `renderer failed to load (${errorMessage(err)})` }
    }
    const { mermaid, purify } = libs
    let result: MermaidResult
    try {
      ensureConfigured(mermaid, themeKey)
      await mermaid.parse(code) // throws a readable parse error for invalid input
      const out = await mermaid.render(id, code)
      result = { svg: sanitizeSvg(purify, out.svg) }
    } catch (err) {
      result = { error: errorMessage(err) }
    } finally {
      cleanupTempNodes(id)
    }
    remember(key, result)
    return result
  }).catch((err) => ({ error: errorMessage(err) }))
}

/* ------------------------------------------------------------------ export helpers */

/** Build a standalone SVG document (XML, explicit size, solid background) from the rendered markup. */
export function toStandaloneSvg(svgMarkup: string, background: string): { xml: string; width: number; height: number } {
  const holder = document.createElement('div')
  holder.innerHTML = svgMarkup // already-sanitized markup; detached node, nothing executes
  const svg = holder.querySelector('svg')
  if (!svg) throw new Error('No SVG to export')
  const vb = svg.getAttribute('viewBox')?.split(/[\s,]+/).map(Number) ?? []
  const width = vb.length === 4 && vb[2] > 0 ? Math.ceil(vb[2]) : 800
  const height = vb.length === 4 && vb[3] > 0 ? Math.ceil(vb[3]) : 600
  svg.setAttribute('xmlns', 'http://www.w3.org/2000/svg')
  svg.setAttribute('width', String(width))
  svg.setAttribute('height', String(height))
  svg.style.maxWidth = ''
  svg.style.minWidth = ''
  svg.style.margin = ''
  svg.style.backgroundColor = background
  const xml = new XMLSerializer().serializeToString(svg)
  return { xml: `<?xml version="1.0" encoding="UTF-8"?>\n${xml}`, width, height }
}
