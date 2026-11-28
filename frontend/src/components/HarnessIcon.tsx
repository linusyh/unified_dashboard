import { Bot, Braces, Feather, Orbit, Send, SquareTerminal, type LucideIcon } from 'lucide-react'

/**
 * Small per-harness glyph. These are deliberately generic lucide icons (not vendor logos or
 * brand marks), each with an accent colour matching that harness's badge. The text label is
 * always rendered next to it by the caller, so the icon itself is decorative (aria-hidden).
 */
const HARNESS_ICONS: Record<string, { icon: LucideIcon; color: string }> = {
  claude: { icon: Feather, color: 'text-amber-300' },
  codex: { icon: Braces, color: 'text-emerald-300' },
  opencode: { icon: SquareTerminal, color: 'text-violet-400' },
  antigravity: { icon: Orbit, color: 'text-sky-400' },
  hermes: { icon: Send, color: 'text-rose-400' },
}

const FALLBACK = { icon: Bot, color: 'text-slate-400' }

export function HarnessIcon({
  harness,
  className = 'h-3 w-3',
  colored = true,
}: {
  harness: string
  /** Size (and any extra) classes; defaults to 12px. */
  className?: string
  /** Use the harness accent colour (default) or inherit the surrounding text colour. */
  colored?: boolean
}) {
  const { icon: Icon, color } = HARNESS_ICONS[harness] ?? FALLBACK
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
