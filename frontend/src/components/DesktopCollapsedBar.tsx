import { ChevronDown, MessageSquarePlus, PanelLeftOpen, X } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import type { NavTab } from '../types/api'
import { NAV_ITEMS, NAV_SECTIONS } from './Sidebar'

interface DesktopCollapsedBarProps {
  activeTab: NavTab
  recentTabs: NavTab[]
  activeSection: string | null
  sectionCounts: Partial<Record<string, number>>
  sessionCount: number
  runningContainers: number
  threadCount: number
  onSelect: (tab: NavTab) => void
  onSelectSection: (tab: NavTab, section: string) => void
  onCloseTab: (tab: NavTab) => void
  onOpenOverlay: () => void
  commentMode: boolean
  onToggleCommentMode: () => void
  commentsDrawerOpen: boolean
  onToggleCommentsDrawer: () => void
  activeCommentSetName: string
  openCommentCount: number
}

const SHORT_LABELS: Partial<Record<NavTab, string>> = {
  chat: 'Chat',
  brain: 'Brain',
  system: 'System',
}

export function DesktopCollapsedBar({
  activeTab,
  recentTabs,
  activeSection,
  sectionCounts,
  sessionCount,
  runningContainers,
  threadCount,
  onSelect,
  onSelectSection,
  onCloseTab,
  onOpenOverlay,
  commentMode,
  onToggleCommentMode,
  commentsDrawerOpen,
  onToggleCommentsDrawer,
  activeCommentSetName,
  openCommentCount,
}: DesktopCollapsedBarProps) {
  const [menuOpen, setMenuOpen] = useState(false)
  const menuRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!menuOpen) return
    const onPointerDown = (e: PointerEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setMenuOpen(false)
      }
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setMenuOpen(false)
    }
    window.addEventListener('pointerdown', onPointerDown)
    window.addEventListener('keydown', onKeyDown)
    return () => {
      window.removeEventListener('pointerdown', onPointerDown)
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [menuOpen])

  const badgeFor = (badgeKey?: 'sessions' | 'docker' | 'threads'): number | null => {
    if (badgeKey === 'sessions') return sessionCount
    if (badgeKey === 'docker') return runningContainers
    if (badgeKey === 'threads') return threadCount
    return null
  }

  const activeItem = NAV_ITEMS.find((i) => i.id === activeTab) ?? NAV_ITEMS[0]
  const activeSections = (NAV_SECTIONS as Partial<Record<NavTab, (typeof NAV_SECTIONS)['brain']>>)[activeTab] ?? null
  const activeSectionObj = activeSections?.find((s) => s.id === activeSection) ?? activeSections?.[0] ?? null
  const SwitcherIcon = activeSectionObj ? activeSectionObj.icon : activeItem.icon
  const switcherLabel = activeSectionObj ? activeSectionObj.label : (SHORT_LABELS[activeItem.id] ?? activeItem.label)
  const switcherTooltip = activeSectionObj ? `${activeItem.label} / ${activeSectionObj.label}` : activeItem.label

  return (
    <div className="hidden md:flex items-end justify-between gap-2 px-3 pt-1.5 border-b border-slate-800/80 bg-slate-950/95">
      {/* Left: temporary slide-over trigger + quick page/section dropdown */}
      <div className="flex shrink-0 items-center gap-1.5 pb-0.5">
        <button
          onClick={onOpenOverlay}
          className="inline-flex h-7 w-7 items-center justify-center rounded-md bg-slate-900 hover:bg-slate-800 border border-slate-800 text-slate-200 transition-colors"
          title="Open sidebar temporarily (without pinning)"
          aria-label="Open sidebar temporarily"
        >
          <PanelLeftOpen className="h-3.5 w-3.5 text-cyan-400" />
        </button>

        {/* Quick Page & Section Switcher */}
        <div ref={menuRef} className="relative">
          <button
            type="button"
            onClick={() => setMenuOpen((v) => !v)}
            aria-expanded={menuOpen}
            aria-haspopup="menu"
            className={`inline-flex h-7 w-40 items-center justify-between gap-1.5 rounded-md border px-2.5 text-xs font-medium transition-colors ${
              menuOpen
                ? 'border-cyan-500/50 bg-cyan-500/15 text-cyan-200'
                : 'border-slate-800 bg-slate-900 text-slate-200 hover:bg-slate-800'
            }`}
            title={`Switch page or section (${switcherTooltip})`}
          >
            <span className="flex min-w-0 items-center gap-1.5">
              <SwitcherIcon className="h-3.5 w-3.5 shrink-0 text-cyan-400" />
              <span className="truncate">{switcherLabel}</span>
            </span>
            <ChevronDown className={`h-3 w-3 shrink-0 text-slate-400 transition-transform ${menuOpen ? 'rotate-180' : ''}`} />
          </button>

          {menuOpen && (
            <div
              role="menu"
              className="aod-pop-in absolute left-0 top-full z-50 mt-1.5 w-64 max-h-[75vh] overflow-y-auto rounded-xl border border-slate-800 bg-slate-950 p-1.5 shadow-2xl"
            >
              {NAV_ITEMS.map((item) => {
                const Icon = item.icon
                const active = activeTab === item.id
                const badge = badgeFor(item.badgeKey)
                const children = (NAV_SECTIONS as Partial<Record<NavTab, (typeof NAV_SECTIONS)['brain']>>)[item.id] ?? null
                return (
                  <div key={item.id} className="space-y-0.5">
                    <button
                      role="menuitem"
                      onClick={() => {
                        onSelect(item.id)
                        setMenuOpen(false)
                      }}
                      className={`w-full flex items-center justify-between rounded-lg px-2.5 py-1.5 text-xs font-medium transition-colors ${
                        active && !children
                          ? 'bg-cyan-500/15 text-cyan-200 border border-cyan-500/30'
                          : active
                            ? 'text-cyan-300 hover:bg-slate-900'
                            : 'text-slate-300 hover:bg-slate-900 hover:text-slate-100'
                      }`}
                    >
                      <span className="flex items-center gap-2">
                        <Icon className="h-3.5 w-3.5 shrink-0" />
                        {item.label}
                      </span>
                      {badge !== null && badge > 0 && (
                        <span className="rounded-full bg-slate-800 px-1.5 py-px text-[10px] tabular-nums text-slate-300">
                          {badge}
                        </span>
                      )}
                    </button>
                    {children && (
                      <div className="ml-4 space-y-0.5 border-l border-slate-800 pl-2 pb-1">
                        {children.map((child) => {
                          const ChildIcon = child.icon
                          const childActive = active && activeSection === child.id
                          const count = sectionCounts[child.id]
                          return (
                            <button
                              key={child.id}
                              role="menuitem"
                              onClick={() => {
                                onSelectSection(item.id, child.id)
                                setMenuOpen(false)
                              }}
                              className={`w-full flex items-center justify-between rounded-md px-2 py-1 text-[11px] font-medium transition-colors ${
                                childActive
                                  ? 'bg-cyan-500/15 text-cyan-200 border border-cyan-500/30'
                                  : 'text-slate-400 hover:bg-slate-900 hover:text-slate-100'
                              }`}
                            >
                              <span className="flex items-center gap-1.5">
                                <ChildIcon className="h-3 w-3 shrink-0" />
                                {child.label}
                              </span>
                              {count !== undefined && (
                                <span className="rounded-full bg-slate-800 px-1.5 py-px text-[10px] tabular-nums text-slate-300">
                                  {count}
                                </span>
                              )}
                            </button>
                          )
                        })}
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          )}
        </div>
      </div>

      {/* Center: browser-tab style strip (opened tabs in stable order) */}
      <nav
        aria-label="Open pages"
        className="flex min-w-0 flex-1 items-end gap-0.5 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
      >
        {recentTabs.map((tabId) => {
          const item = NAV_ITEMS.find((i) => i.id === tabId)
          if (!item) return null
          const Icon = item.icon
          const active = activeTab === item.id
          const badge = badgeFor(item.badgeKey)
          return (
            <div
              key={item.id}
              className={`group relative inline-flex shrink-0 items-center rounded-t-lg border-x border-t transition-colors ${
                active
                  ? '-mb-px h-[33px] pb-px border-slate-700/90 bg-slate-900 text-slate-100 shadow-xs'
                  : 'h-8 border-slate-800/80 bg-slate-900/30 text-slate-400 hover:border-slate-700/80 hover:bg-slate-900/70 hover:text-slate-200'
              }`}
            >
              <button
                type="button"
                aria-current={active ? 'page' : undefined}
                onClick={() => onSelect(item.id)}
                title={item.label}
                className="inline-flex h-full items-center gap-1.5 pl-2.5 pr-1 text-xs font-medium whitespace-nowrap"
              >
                <Icon className={`h-3.5 w-3.5 shrink-0 ${active ? 'text-cyan-400' : ''}`} />
                <span>{SHORT_LABELS[item.id] ?? item.label}</span>
                {badge !== null && badge > 0 && (
                  <span
                    className={`rounded-full px-1.5 py-px text-[10px] tabular-nums ${
                      active ? 'bg-cyan-500/20 text-cyan-200' : 'bg-slate-800/90 text-slate-400'
                    }`}
                  >
                    {badge}
                  </span>
                )}
              </button>
              <button
                type="button"
                disabled={recentTabs.length <= 1}
                onClick={(e) => {
                  e.stopPropagation()
                  onCloseTab(item.id)
                }}
                title={`Close ${item.label} tab`}
                aria-label={`Close ${item.label} tab`}
                className={`mr-1 rounded p-0.5 transition-colors ${
                  recentTabs.length <= 1
                    ? 'invisible pointer-events-none'
                    : active
                      ? 'text-slate-400 hover:bg-slate-800 hover:text-slate-100'
                      : 'text-slate-500 hover:bg-slate-800 hover:text-slate-200'
                }`}
              >
                <X className="h-3 w-3" />
              </button>
            </div>
          )
        })}
      </nav>

      {/* Right: grouped comment controls */}
      <div data-comment-ui="true" className="flex shrink-0 items-center pb-0.5">
        <div className="inline-flex h-7 items-stretch overflow-hidden rounded-md border border-slate-800 bg-slate-900 divide-x divide-slate-800">
          <button
            type="button"
            onClick={onToggleCommentMode}
            className={`inline-flex items-center gap-1.5 px-2.5 text-xs font-medium transition-colors ${
              commentMode
                ? 'bg-cyan-400 text-slate-950 font-semibold'
                : 'text-slate-200 hover:bg-slate-800'
            }`}
          >
            <MessageSquarePlus className="h-3.5 w-3.5" />
            <span>{commentMode ? 'Commenting' : 'Comment'}</span>
          </button>
          <button
            type="button"
            onClick={onToggleCommentsDrawer}
            aria-expanded={commentsDrawerOpen}
            title={`Open comments drawer (${activeCommentSetName}.json)`}
            className={`inline-flex items-center gap-1.5 px-2 text-xs transition-colors ${
              commentsDrawerOpen
                ? 'bg-slate-800 text-white'
                : 'text-slate-200 hover:bg-slate-800'
            }`}
          >
            <span className="font-mono text-[11px]">{activeCommentSetName}</span>
            <span className="rounded-full bg-cyan-400 px-1.5 py-px text-[10px] font-bold leading-none text-slate-950 tabular-nums">
              {openCommentCount}
            </span>
          </button>
        </div>
      </div>
    </div>
  )
}
