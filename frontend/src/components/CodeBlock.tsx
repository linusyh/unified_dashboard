import { Check, Copy, Sparkles } from 'lucide-react'
import { useState, type ReactNode } from 'react'
import { api } from '../api/client'
import type { ArtifactKind } from '../types/api'
import { openArtifactInTab } from '../utils/openArtifact'

/** Write text to the clipboard; resolves false instead of throwing (e.g. insecure context). */
export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}

function artifactKindForLanguage(language: string): ArtifactKind | null {
  const norm = language.trim().toLowerCase()
  if (norm === 'html' || norm === 'htm') return 'html'
  if (norm === 'svg') return 'svg'
  return null
}

function guessArtifactTitle(code: string, kind: ArtifactKind): string {
  const titleMatch = /<title>([^<]{1,80})<\/title>/i.exec(code)
  if (titleMatch?.[1]?.trim()) return titleMatch[1].trim()
  const h1Match = /<h1[^>]*>([^<]{1,80})<\/h1>/i.exec(code)
  if (h1Match?.[1]?.trim()) return h1Match[1].trim()
  return kind === 'svg' ? 'Chat SVG Artifact' : 'Chat HTML Artifact'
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
  const [savingArtifact, setSavingArtifact] = useState(false)
  const artifactKind = artifactKindForLanguage(language)

  const handleCopy = () => {
    void copyText(code).then((ok) => {
      if (!ok) return
      setCopied(true)
      setTimeout(() => setCopied(false), 1600)
    })
  }

  const handleSaveArtifact = async () => {
    if (!artifactKind || savingArtifact) return
    setSavingArtifact(true)
    try {
      const filename = artifactKind === 'svg' ? 'index.svg' : 'index.html'
      const res = await api.createArtifact({
        title: guessArtifactTitle(code, artifactKind),
        kind: artifactKind,
        files: { [filename]: code },
        summary: 'Saved from Unified Chat code block',
        author: 'chat',
      })
      openArtifactInTab(res.artifact.id)
    } catch {
      // ignore — user can retry
    } finally {
      setSavingArtifact(false)
    }
  }

  return (
    <div className="my-2.5 rounded-lg bg-[#050507] border border-slate-800 overflow-hidden">
      <div className="flex items-center justify-between px-3 py-1.5 bg-[#0d0d10] border-b border-[#1a1a20] text-[10px] font-mono text-[#9b9ba8]">
        <span className="uppercase tracking-wider">{language || 'code'}</span>
        <div className="flex items-center gap-1.5">
          {artifactKind && (
            <button
              onClick={() => void handleSaveArtifact()}
              disabled={savingArtifact}
              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-cyan-500/15 text-cyan-300 disabled:opacity-50"
              title="Save and preview as an interactive Artifact"
            >
              <Sparkles className="h-3 w-3" />
              {savingArtifact ? 'Saving...' : 'Save Artifact'}
            </button>
          )}
          <button
            onClick={handleCopy}
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-[#1a1a20] text-[#cbcbd4]"
            title="Copy code"
          >
            {copied ? <Check className="h-3 w-3 text-emerald-400" /> : <Copy className="h-3 w-3" />}
            {copied ? 'Copied' : 'Copy'}
          </button>
        </div>
      </div>
      <pre className="p-3 font-mono text-xs text-[#f4f4f6] overflow-x-auto leading-relaxed">
        <code>{code}</code>
      </pre>
      {footer}
    </div>
  )
}
