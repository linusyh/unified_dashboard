import { Check, Copy } from 'lucide-react'
import { useEffect, useState } from 'react'
import { copyText } from './CodeBlock'

/**
 * The dashboard thread ID as a click-to-copy chip. The thread ID is the one stable handle
 * (URLs, `shared-brain send`, handoffs); the harness's own session ID only goes in the
 * tooltip since it is rarely needed.
 */
export function ThreadIdChip({ threadId, sessionId }: { threadId: string; sessionId?: string | null }) {
  const [state, setState] = useState<'idle' | 'copied' | 'failed'>('idle')
  useEffect(() => {
    if (state === 'idle') return
    const t = window.setTimeout(() => setState('idle'), 1500)
    return () => window.clearTimeout(t)
  }, [state])
  const title = [
    state === 'failed' ? 'Copy failed: select the ID and copy it manually' : 'Click to copy the thread ID',
    sessionId ? `Harness session: ${sessionId}` : '',
  ]
    .filter(Boolean)
    .join('\n')
  return (
    <button
      type="button"
      onClick={async () => setState((await copyText(threadId)) ? 'copied' : 'failed')}
      title={title}
      aria-label={`Copy thread ID ${threadId}`}
      className="group inline-flex items-center gap-1 rounded border border-slate-700/80 bg-slate-800/60 px-1.5 py-0.5 font-mono text-[10px] text-slate-300 transition-colors hover:border-slate-500 hover:text-white"
    >
      <span className="select-all">{threadId}</span>
      {state === 'copied' ? (
        <Check className="h-2.5 w-2.5 text-emerald-300" />
      ) : (
        <Copy
          className={`h-2.5 w-2.5 ${state === 'failed' ? 'text-rose-300' : 'text-slate-500 group-hover:text-slate-300'}`}
        />
      )}
      <span className="sr-only" aria-live="polite">
        {state === 'copied' ? 'Copied' : ''}
      </span>
    </button>
  )
}
