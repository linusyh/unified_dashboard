import 'katex/dist/katex.min.css'
import { Check, Copy } from 'lucide-react'
import { useState } from 'react'
import ReactMarkdown from 'react-markdown'
import rehypeKatex from 'rehype-katex'
import remarkGfm from 'remark-gfm'
import remarkMath from 'remark-math'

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

function CodeBlock({ language, code }: { language: string; code: string }) {
  const [copied, setCopied] = useState(false)

  const handleCopy = () => {
    navigator.clipboard.writeText(code)
    setCopied(true)
    setTimeout(() => setCopied(false), 1600)
  }

  return (
    <div className="my-2.5 rounded-lg bg-[#050507] border border-slate-800 overflow-hidden">
      <div className="flex items-center justify-between px-3 py-1.5 bg-[#0d0d10] border-b border-[#1a1a20] text-[10px] font-mono text-[#9b9ba8]">
        <span className="uppercase tracking-wider">{language || 'code'}</span>
        <button
          onClick={handleCopy}
          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-[#1a1a20] text-[#cbcbd4]"
          title="Copy code"
        >
          {copied ? <Check className="h-3 w-3 text-emerald-400" /> : <Copy className="h-3 w-3" />}
          {copied ? 'Copied' : 'Copy'}
        </button>
      </div>
      <pre className="p-3 font-mono text-xs text-[#f4f4f6] overflow-x-auto leading-relaxed">
        <code>{code}</code>
      </pre>
    </div>
  )
}

export function MarkdownMessage({ content }: { content: string }) {
  const prepared = normalizeMathDelimiters(content)

  return (
    <div className="md-body text-sm leading-relaxed text-slate-100 space-y-2.5 break-words">
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkMath]}
        rehypePlugins={[[rehypeKatex, { strict: false, throwOnError: false }]]}
        components={{
          h1: ({ children }) => (
            <h1 className="text-lg font-semibold text-slate-100 mt-3 mb-1.5 pb-1 border-b border-slate-800">
              {children}
            </h1>
          ),
          h2: ({ children }) => (
            <h2 className="text-base font-semibold text-slate-100 mt-3 mb-1.5">{children}</h2>
          ),
          h3: ({ children }) => (
            <h3 className="text-sm font-semibold text-slate-100 mt-2.5 mb-1">{children}</h3>
          ),
          h4: ({ children }) => (
            <h4 className="text-xs font-semibold uppercase tracking-wide text-slate-300 mt-2 mb-1">
              {children}
            </h4>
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
          a: ({ href, children }) => (
            <a
              href={href}
              target="_blank"
              rel="noreferrer"
              className="text-cyan-400 hover:underline underline-offset-2"
            >
              {children}
            </a>
          ),
          table: ({ children }) => (
            <div className="my-2.5 overflow-x-auto rounded-lg border border-slate-800">
              <table className="w-full text-xs border-collapse">{children}</table>
            </div>
          ),
          thead: ({ children }) => <thead className="bg-slate-950/70 text-slate-300">{children}</thead>,
          th: ({ children }) => (
            <th className="px-3 py-2 text-left font-semibold border-b border-slate-800">{children}</th>
          ),
          td: ({ children }) => (
            <td className="px-3 py-2 border-t border-slate-800/70 text-slate-200">{children}</td>
          ),
          pre: ({ children }) => <>{children}</>,
          code: ({ className, children }) => {
            const raw = String(children ?? '')
            const match = /language-([^\s]+)/.exec(className || '')
            const isBlock = Boolean(match) || raw.includes('\n')
            if (isBlock) {
              return <CodeBlock language={match?.[1] ?? ''} code={raw.replace(/\n$/, '')} />
            }
            return (
              <code className="rounded bg-slate-800/80 border border-slate-700/60 px-1.5 py-0.5 font-mono text-[12px] text-cyan-300">
                {children}
              </code>
            )
          },
        }}
      >
        {prepared}
      </ReactMarkdown>
    </div>
  )
}
