/**
 * Text size on touch screens (phones, tablets): set in the sidebar's theme switcher, stored per
 * browser, applied by CSS in index.css under (hover: none) and (pointer: coarse). Desktop is
 * unaffected. Only text grows; spacing stays, so a phone keeps its layout width.
 */
export type TextSize = 'compact' | 'comfortable' | 'large'

export const TEXT_SIZES: Array<{ id: TextSize; label: string }> = [
  { id: 'compact', label: 'Compact (chat 14px)' },
  { id: 'comfortable', label: 'Comfortable (chat 16px)' },
  { id: 'large', label: 'Large (chat 18px)' },
]

export const TEXT_SIZE_KEY = 'aod-text-size'
export const TEXT_SIZE_EVENT = 'aod:text-size'

const TERMINAL_PX: Record<TextSize, number> = { compact: 13, comfortable: 14, large: 16 }

export function savedTextSize(): TextSize {
  try {
    const v = localStorage.getItem(TEXT_SIZE_KEY)
    return v === 'comfortable' || v === 'large' ? v : 'compact'
  } catch {
    return 'compact'
  }
}

export function isTouchScreen(): boolean {
  return window.matchMedia('(hover: none) and (pointer: coarse)').matches
}

/** xterm font size for the current setting (13px on desktop and in Compact). */
export function terminalFontSize(): number {
  if (!isTouchScreen()) return TERMINAL_PX.compact
  const v = document.documentElement.dataset.textSize as TextSize | undefined
  return TERMINAL_PX[v && v in TERMINAL_PX ? v : 'compact']
}
