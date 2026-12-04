import type { NavTab } from '../types/api'

/**
 * URL scheme (History API, no router dependency):
 *   /overview, /files, /desktop, /voice
 *   /brain[/<section>], /docker[/<section>], /harnesses[/<section>], /system[/<section>]: pages with sections
 *     (shown as a tree in the sidebar; the first section is the bare path)
 *   /chat               /chat/<threadId>
 *   /terminal           /terminal/<sessionName>
 * Anything else (including "/") resolves to /overview.
 */
export const NAV_TABS: readonly NavTab[] = ['overview', 'chat', 'artifacts', 'brain', 'terminal', 'files', 'desktop', 'voice', 'harnesses', 'docker', 'system']

/** Sections of a page, in sidebar order; the first one is the default. */
export const PAGE_SECTIONS = {
  brain: ['memory', 'skills', 'context'],
  docker: ['containers', 'images', 'volumes'],
  harnesses: ['agents', 'remote'],
  system: ['health', 'sessions'],
} as const satisfies Partial<Record<NavTab, readonly string[]>>

export type SectionedTab = keyof typeof PAGE_SECTIONS
export type BrainSection = (typeof PAGE_SECTIONS.brain)[number]
export type DockerSection = (typeof PAGE_SECTIONS.docker)[number]
export type CredentialsSection = (typeof PAGE_SECTIONS.harnesses)[number]
export type SystemSection = (typeof PAGE_SECTIONS.system)[number]

export function sectionsOf(tab: NavTab): readonly string[] | null {
  return (PAGE_SECTIONS as Partial<Record<NavTab, readonly string[]>>)[tab] ?? null
}

/** The given section if the tab has it, else the tab's default section (null for unsectioned tabs). */
export function normalizeSection(tab: NavTab, section: string | null | undefined): string | null {
  const list = sectionsOf(tab)
  if (!list) return null
  return section && list.includes(section) ? section : list[0]
}

export interface AppRoute {
  tab: NavTab
  threadId: string | null
  artifactId: string | null
  session: string | null
  section: string | null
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
  if (!isNavTab(head)) return { tab: 'overview', threadId: null, artifactId: null, session: null, section: null }
  // Rejoin the rest so a value containing an encoded or literal "/" survives.
  const rest = parts.length > 1 ? safeDecode(parts.slice(1).join('/')) : null
  return {
    tab: head,
    threadId: head === 'chat' ? rest : null,
    artifactId: head === 'artifacts' ? rest : null,
    session: head === 'terminal' ? rest : null,
    section: normalizeSection(head, rest),
  }
}

export function buildPath(
  tab: NavTab,
  threadId: string | null,
  session: string | null,
  section: string | null = null,
  artifactId: string | null = null,
): string {
  const list = sectionsOf(tab)
  if (list) {
    const s = normalizeSection(tab, section)
    return s === list[0] ? `/${tab}` : `/${tab}/${s}`
  }
  if (tab === 'chat' && threadId) return `/chat/${encodeURIComponent(threadId)}`
  if (tab === 'artifacts' && artifactId) return `/artifacts/${encodeURIComponent(artifactId)}`
  if (tab === 'terminal' && session) return `/terminal/${encodeURIComponent(session)}`
  return `/${tab}`
}
