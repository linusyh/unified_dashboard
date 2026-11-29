import { Bot, Send, Square } from 'lucide-react'

// Marks from the Claude Platform docs, the AGENTS.md project, and the Google
// Antigravity press kit.
const HARNESS_MARKS: Record<string, string> = {
  claude: new URL('../assets/harnesses/claude.svg', import.meta.url).href,
  codex: new URL('../assets/harnesses/codex.svg', import.meta.url).href,
  antigravity: new URL('../assets/harnesses/antigravity.svg', import.meta.url).href,
}

export function HarnessIcon({
  harness,
  className = 'h-3 w-3',
  colored = true,
}: {
  harness: string
  className?: string
  colored?: boolean
}) {
  const mark = HARNESS_MARKS[harness]
  if (mark) {
    return (
      <img src={mark} alt="" aria-hidden="true" data-harness-icon={harness} className={`shrink-0 object-contain ${className}`} />
    )
  }

  // Harnesses without a recognizable mark fall back to a generic glyph in their badge colour.
  const [Icon, color] =
    harness === 'opencode'
      ? [Square, 'text-violet-400']
      : harness === 'hermes'
        ? [Send, 'text-rose-400']
        : [Bot, 'text-slate-400']
  return (
    <Icon
      aria-hidden="true"
      focusable="false"
      data-harness-icon={harness}
      strokeWidth={2.25}
      className={`shrink-0 ${colored ? color : ''} ${className}`}
    />
  )
}
