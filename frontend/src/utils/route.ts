import type { NavTab } from '../types/api'

/**
 * URL scheme (History API, no router dependency):
 *   /overview, /brain, /files, /desktop, /harnesses, /docker, /system
 *   /chat               /chat/<threadId>
 *   /terminal           /terminal/<sessionName>
 * Anything else (including "/") resolves to /overview.
 */
export const NAV_TABS: readonly NavTab[] = ['overview', 'chat', 'brain', 'terminal', 'files', 'desktop', 'harnesses', 'docker', 'system']

export interface AppRoute {
  tab: NavTab
  threadId: string | null
  session: string | null
}

function isNavTab(value: string): value is NavTab {
  return (NAV_TABS as readonly string[]).includes(value)
}

function safeDecode(segment: string): string | null {
  try {
    const decoded = decodeURIComponent(segment)
    return decoded || null
  } catch {
    return null
  }
}

export function parseRoute(pathname: string): AppRoute {
  const parts = pathname.split('/').filter(Boolean)
  const head = parts[0] ?? ''
  if (!isNavTab(head)) return { tab: 'overview', threadId: null, session: null }
  // Rejoin the rest so a value containing an encoded or literal "/" survives.
  const rest = parts.length > 1 ? safeDecode(parts.slice(1).join('/')) : null
  return {
    tab: head,
    threadId: head === 'chat' ? rest : null,
    session: head === 'terminal' ? rest : null,
  }
}

export function buildPath(tab: NavTab, threadId: string | null, session: string | null): string {
  if (tab === 'chat' && threadId) return `/chat/${encodeURIComponent(threadId)}`
  if (tab === 'terminal' && session) return `/terminal/${encodeURIComponent(session)}`
  return `/${tab}`
}
