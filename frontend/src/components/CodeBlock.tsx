import { Check, Copy } from 'lucide-react'
import { useState, type ReactNode } from 'react'

/** Write text to the clipboard; resolves false instead of throwing (e.g. insecure context). */
export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}

export function CodeBlock({
  language,
  code,
  footer,
}: {
  language: string
  code: string
  /** Optional note rendered under the code (e.g. a mermaid render error). */
  footer?: ReactNode
}) {
  const [copied, setCopied] = useState(false)

  const handleCopy = () => {
    void copyText(code).then((ok) => {
      if (!ok) return
      setCopied(true)
      setTimeout(() => setCopied(false), 1600)
    })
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
      {footer}
    </div>
  )
}
