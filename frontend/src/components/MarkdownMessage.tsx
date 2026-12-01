import 'katex/dist/katex.min.css'
import { Component, createContext, lazy, memo, Suspense, useContext, useMemo, type ReactNode } from 'react'
import ReactMarkdown, { defaultUrlTransform, type Components } from 'react-markdown'
import rehypeKatex from 'rehype-katex'
import remarkGfm from 'remark-gfm'
import remarkMath from 'remark-math'
import { CodeBlock } from './CodeBlock'
import { LocalImage, MarkdownImage } from './ChatImage'
import { isImagePath } from '../utils/images'
import { fileUrlPath, openPathInFiles } from '../utils/openPath'
import { remarkFileLinks } from '../utils/remarkFileLinks'

// The diagram UI (and, from it, the mermaid library) is code-split: nothing loads until a message
// actually contains a mermaid fence.
const MermaidDiagram = lazy(() => import('./mermaid/MermaidDiagram').then((m) => ({ default: m.MermaidDiagram })))

/** Falls back to the plain code block if the diagram chunk fails to load (e.g. offline). */
class MermaidLoadBoundary extends Component<{ fallback: ReactNode; children: ReactNode }, { failed: boolean }> {
  state = { failed: false }
  static getDerivedStateFromError() {
    return { failed: true }
  }
  render() {
    return this.state.failed ? this.props.fallback : this.props.children
  }
}

/**
 * Convert \[...\] and \(...\) LaTeX delimiters to $$...$$ and $...$ outside code fences/spans
 * so remark-math + rehype-katex renders both standard LaTeX and Markdown math syntax.
 */
function normalizeMathDelimiters(input: string): string {
  const segments = input.split(/(```[\s\S]*?```|`[^`\n]+`)/g)
  return segments
    .map((seg, idx) => {
      // Odd indices are code fences or inline code spans — preserve verbatim
      if (idx % 2 === 1) return seg
      return seg
        .replace(/\\\[([\s\S]*?)\\\]/g, (_m, expr: string) => `\n$$\n${expr.trim()}\n$$\n`)
        .replace(/\\\(([\s\S]*?)\\\)/g, (_m, expr: string) => `$${expr.trim()}$`)
    })
    .join('')
}

/** Per-message context so the hoisted `code` renderer can see the source text and streaming state. */
const MarkdownSourceContext = createContext<{ source: string; streaming: boolean }>({ source: '', streaming: false })

/**
 * True when the fenced block at [start, end) in `source` ends with a closing fence matching its opener.
 * An unclosed fence (still streaming) runs to the end of the document without one.
 */
function isFenceClosed(source: string, start: number, end: number): boolean {
  const lines = source.slice(start, end).replace(/\s+$/, '').split('\n')
  if (lines.length < 2) return false
  const strip = (l: string) => l.replace(/^(?:\s*>)*\s*/, '')
  const open = /^(`{3,}|~{3,})/.exec(strip(lines[0]))
  const close = /^(`{3,}|~{3,})\s*$/.exec(strip(lines[lines.length - 1]))
  return Boolean(open && close && close[1][0] === open[1][0] && close[1].length >= open[1].length)
}

function MermaidFence({ code, start, end }: { code: string; start?: number; end?: number }) {
  const { source, streaming } = useContext(MarkdownSourceContext)
  const closed = start !== undefined && end !== undefined && isFenceClosed(source, start, end)
  const plain = <CodeBlock language="mermaid" code={code} />
  if (streaming && !closed) return plain
  return (
    <MermaidLoadBoundary fallback={plain}>
      <Suspense fallback={plain}>
        <MermaidDiagram code={code} streaming={streaming} />
      </Suspense>
    </MermaidLoadBoundary>
  )
}

const REMARK_PLUGINS = [remarkGfm, remarkMath, remarkFileLinks]
// eslint-disable-next-line @typescript-eslint/no-explicit-any
const REHYPE_PLUGINS: any[] = [[rehypeKatex, { strict: false, throwOnError: false }]]

// file:// URLs are kept (they open the Files tab, never navigate); everything else gets the
// default sanitising (javascript: and friends are dropped).
const DATA_IMAGE_RE = /^data:image\/(png|jpe?g|gif|webp);base64,/i
function keepFileUrls(url: string, key: string): string {
  if (key === 'src' && DATA_IMAGE_RE.test(url)) return url
  return fileUrlPath(url) ? url : defaultUrlTransform(url)
}

const MD_COMPONENTS: Components = {
  h1: ({ children }) => (
    <h1 className="text-lg font-semibold text-slate-100 mt-3 mb-1.5 pb-1 border-b border-slate-800">
      {children}
    </h1>
  ),
  h2: ({ children }) => <h2 className="text-base font-semibold text-slate-100 mt-3 mb-1.5">{children}</h2>,
  h3: ({ children }) => <h3 className="text-sm font-semibold text-slate-100 mt-2.5 mb-1">{children}</h3>,
  h4: ({ children }) => (
    <h4 className="text-xs font-semibold uppercase tracking-wide text-slate-300 mt-2 mb-1">{children}</h4>
  ),
  p: ({ children }) => <p className="leading-relaxed">{children}</p>,
  ul: ({ children }) => <ul className="list-disc pl-5 space-y-1">{children}</ul>,
  ol: ({ children }) => <ol className="list-decimal pl-5 space-y-1">{children}</ol>,
  li: ({ children }) => <li className="leading-relaxed">{children}</li>,
  blockquote: ({ children }) => (
    <blockquote className="border-l-2 border-cyan-500/60 pl-3 py-0.5 text-slate-300 italic bg-slate-950/40 rounded-r">
      {children}
    </blockquote>
  ),
  hr: () => <hr className="border-slate-800 my-3" />,
  a: ({ href, children }) => {
    const localPath = fileUrlPath(href)
    if (localPath) {
      // file:// links (agents link the files they touched) open in the Files tab.
      const link = (
        <a
          href={href}
          onClick={(e) => {
            e.preventDefault()
            openPathInFiles(localPath)
          }}
          title={`Show ${localPath} in Files`}
          className="text-cyan-400 hover:underline underline-offset-2"
        >
          {children}
        </a>
      )
      if (!isImagePath(localPath)) return link
      return (
        <>
          {link}
          <span className="block">
            <LocalImage path={localPath} small linked />
          </span>
        </>
      )
    }
    return (
    <a
      href={href}
      target="_blank"
      rel="noreferrer"
      className="text-cyan-400 hover:underline underline-offset-2"
    >
      {children}
    </a>
    )
  },
  img: ({ src, alt }) => <MarkdownImage src={typeof src === 'string' ? src : undefined} alt={alt} />,
  table: ({ children }) => (
    <div className="my-2.5 overflow-x-auto rounded-lg border border-slate-800">
      <table className="w-full text-xs border-collapse">{children}</table>
    </div>
  ),
  thead: ({ children }) => <thead className="bg-slate-950/70 text-slate-300">{children}</thead>,
  th: ({ children }) => (
    <th className="px-3 py-2 text-left font-semibold border-b border-slate-800">{children}</th>
  ),
  td: ({ children }) => <td className="px-3 py-2 border-t border-slate-800/70 text-slate-200">{children}</td>,
  pre: ({ children }) => <>{children}</>,
  code: ({ className, children, node }) => {
    const raw = String(children ?? '')
    const match = /language-([^\s]+)/.exec(className || '')
    const isBlock = Boolean(match) || raw.includes('\n')
    if (isBlock) {
      const code = raw.replace(/\n$/, '')
      if (match?.[1].toLowerCase() === 'mermaid') {
        return (
          <MermaidFence code={code} start={node?.position?.start.offset} end={node?.position?.end.offset} />
        )
      }
      return <CodeBlock language={match?.[1] ?? ''} code={code} />
    }
    return (
      <code className="rounded bg-slate-800/80 border border-slate-700/60 px-1.5 py-0.5 font-mono text-[12px] text-cyan-300">
        {children}
      </code>
    )
  },
}

export const MarkdownMessage = memo(function MarkdownMessage({
  content,
  streaming = false,
}: {
  content: string
  /** True while the message is still streaming: unclosed mermaid fences stay as plain code. */
  streaming?: boolean
}) {
  const prepared = useMemo(() => normalizeMathDelimiters(content), [content])
  const ctx = useMemo(() => ({ source: prepared, streaming }), [prepared, streaming])

  return (
    <div className="md-body text-sm leading-relaxed text-slate-100 space-y-2.5 break-words min-w-0 max-w-full">
      <MarkdownSourceContext.Provider value={ctx}>
        <ReactMarkdown
          remarkPlugins={REMARK_PLUGINS}
          rehypePlugins={REHYPE_PLUGINS}
          components={MD_COMPONENTS}
          urlTransform={keepFileUrls}
        >
          {prepared}
        </ReactMarkdown>
      </MarkdownSourceContext.Provider>
    </div>
  )
})
