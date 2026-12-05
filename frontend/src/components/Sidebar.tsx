import {
  Activity,
  BookOpen,
  Bot,
  Box,
  Brain,
  Cpu,
  Database,
  Eye,
  EyeOff,
  FolderOpen,
  Globe,
  KeyRound,
  Layers,
  LayoutDashboard,
  MemoryStick,
  MessageSquare,
  MessageSquarePlus,
  Mic,
  Monitor,
  Moon,
  PanelLeftClose,
  Pin,
  Plug,
  ShieldCheck,
  Sparkles,
  Sun,
  Terminal,
  Wrench,
  X,
} from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { usePingLatency } from '../hooks/usePingLatency'
import type { AccentColor, NavTab, TailscaleStatus, ThemeMode } from '../types/api'
import type { SectionedTab } from '../utils/route'
import { TEXT_SIZES, type TextSize } from '../utils/textSize'

interface SidebarProps {
  activeTab: NavTab
  onSelect: (tab: NavTab) => void
  activeSection: string | null
  onSelectSection: (tab: NavTab, section: string) => void
  sectionCounts: Partial<Record<string, number>>
  desktopHidden: boolean
  onHideDesktop: () => void
  onPinDesktop: () => void
  desktopOverlayOpen: boolean
  onCloseDesktopOverlay: () => void
  mobileOpen: boolean
  onCloseMobile: () => void
  wsConnected: boolean
  tailscale: TailscaleStatus | null
  sessionCount: number
  runningContainers: number
  threadCount: number
  commentMode: boolean
  onToggleCommentMode: () => void
  showPins: boolean
  onTogglePins: () => void
  commentsDrawerOpen: boolean
  onToggleCommentsDrawer: () => void
  activeCommentSetName: string
  openCommentCount: number
  themeMode: ThemeMode
  onChangeThemeMode: (mode: ThemeMode) => void
  accentColor: AccentColor
  onChangeAccentColor: (accent: AccentColor) => void
  textSize: TextSize
  onChangeTextSize: (size: TextSize) => void
}

const ACCENT_SWATCHES: Array<{ id: AccentColor; label: string; dot: string }> = [
  { id: 'green', label: 'Green', dot: '#22c55e' },
  { id: 'orange', label: 'Orange', dot: '#f97316' },
  { id: 'purple', label: 'Purple', dot: '#a855f7' },
  { id: 'cyan', label: 'Cyan', dot: '#06b6d4' },
]

export const NAV_ITEMS: Array<{ id: NavTab; label: string; icon: typeof LayoutDashboard; badgeKey?: 'sessions' | 'docker' | 'threads' }> = [
  { id: 'overview', label: 'Overview', icon: LayoutDashboard },
  { id: 'chat', label: 'Unified Chat', icon: MessageSquare, badgeKey: 'threads' },
  { id: 'artifacts', label: 'Artifacts', icon: Sparkles },
  { id: 'brain', label: 'Shared Brain', icon: Brain },
  { id: 'terminal', label: 'Terminal', icon: Terminal, badgeKey: 'sessions' },
  { id: 'files', label: 'Files', icon: FolderOpen },
  { id: 'desktop', label: 'Desktop', icon: Monitor },
  { id: 'voice', label: 'Voice', icon: Mic },
  { id: 'harnesses', label: 'Credentials', icon: KeyRound },
  { id: 'docker', label: 'Docker', icon: Box, badgeKey: 'docker' },
  { id: 'system', label: 'System Health', icon: Cpu },
]

// Page sections shown as an always-expanded tree under their nav item.
// Ids and order must match PAGE_SECTIONS in utils/route.ts.
export const NAV_SECTIONS: Record<SectionedTab, Array<{ id: string; label: string; icon: typeof LayoutDashboard }>> = {
  brain: [
    { id: 'memory', label: 'Memory Pool', icon: BookOpen },
    { id: 'skills', label: 'Skills Registry', icon: Wrench },
    { id: 'context', label: 'Context & MCP', icon: Plug },
  ],
  docker: [
    { id: 'containers', label: 'Containers', icon: Box },
    { id: 'images', label: 'Images', icon: Layers },
    { id: 'volumes', label: 'Volumes', icon: Database },
  ],
  harnesses: [
    { id: 'agents', label: 'Agents', icon: Bot },
    { id: 'remote', label: 'Remote access', icon: Globe },
  ],
  system: [
    { id: 'health', label: 'Health', icon: Activity },
    { id: 'sessions', label: 'Session cleanup', icon: MemoryStick },
  ],
}

export function Sidebar({
  activeTab,
  onSelect,
  activeSection,
  onSelectSection,
  sectionCounts,
  desktopHidden,
  onHideDesktop,
  onPinDesktop,
  desktopOverlayOpen,
  onCloseDesktopOverlay,
  mobileOpen,
  onCloseMobile,
  wsConnected,
  tailscale,
  sessionCount,
  runningContainers,
  threadCount,
  commentMode,
  onToggleCommentMode,
  showPins,
  onTogglePins,
  commentsDrawerOpen,
  onToggleCommentsDrawer,
  activeCommentSetName,
  openCommentCount,
  themeMode,
  onChangeThemeMode,
  accentColor,
  onChangeAccentColor,
  textSize,
  onChangeTextSize,
}: SidebarProps) {
  const pingMs = usePingLatency()
  const drawerDialogRef = useRef<HTMLDialogElement>(null)
  const drawerOpen = mobileOpen || (desktopHidden && desktopOverlayOpen)
  // Keep drawer content mounted briefly during close so the slide-out transition is visible.
  const [drawerMounted, setDrawerMounted] = useState(drawerOpen)

  useEffect(() => {
    if (drawerOpen) {
      setDrawerMounted(true)
      return
    }
    const timer = window.setTimeout(() => setDrawerMounted(false), 360)
    return () => window.clearTimeout(timer)
  }, [drawerOpen])

  const closeDrawer = () => {
    if (mobileOpen) onCloseMobile()
    if (desktopOverlayOpen) onCloseDesktopOverlay()
  }

  useEffect(() => {
    const dialog = drawerDialogRef.current
    if (!dialog || !drawerOpen) return
    const desktop = window.matchMedia('(min-width: 48rem)')
    if (desktop.matches && mobileOpen) {
      onCloseMobile()
      return
    }
    if (!dialog.open) dialog.showModal()
    const onViewportChange = () => {
      if (desktop.matches && mobileOpen) onCloseMobile()
      if (!desktop.matches && desktopOverlayOpen) onCloseDesktopOverlay()
    }
    desktop.addEventListener('change', onViewportChange)
    return () => {
      desktop.removeEventListener('change', onViewportChange)
      if (dialog.open) dialog.close()
    }
  }, [drawerOpen, mobileOpen, desktopOverlayOpen, onCloseMobile, onCloseDesktopOverlay])

  const content = (
    <div className="flex min-h-full flex-col bg-slate-950 border-r border-slate-800/80 w-64 max-w-full md:h-full">
      <div className="px-4 py-3.5 border-b border-slate-800/80 space-y-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2.5">
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-cyan-500/15 border border-cyan-500/30 text-cyan-400">
              <Activity className="h-4 w-4" />
            </div>
            <div>
              <div className="text-sm font-semibold tracking-tight text-slate-100">Agent Ops</div>
              <div className="text-[11px] text-slate-400">CachyOS · Phase 3</div>
            </div>
          </div>
          <div className="flex items-center gap-1">
            {desktopHidden ? (
              <>
                <button
                  onClick={() => {
                    onPinDesktop()
                    onCloseDesktopOverlay()
                  }}
                  className="hidden md:inline-flex items-center justify-center rounded-md p-1.5 text-cyan-300 bg-cyan-500/10 border border-cyan-500/30 hover:bg-cyan-500/20 transition-colors"
                  title="Pin sidebar persistently"
                  aria-label="Pin sidebar persistently"
                >
                  <Pin className="h-4 w-4" />
                </button>
                <button
                  onClick={closeDrawer}
                  className="hidden md:inline-flex rounded-md p-1.5 text-slate-400 hover:bg-slate-800 hover:text-slate-100 transition-colors"
                  title="Close temporary sidebar"
                  aria-label="Close temporary sidebar"
                >
                  <X className="h-4 w-4" />
                </button>
              </>
            ) : (
              <button
                onClick={onHideDesktop}
                className="hidden md:inline-flex rounded-md p-1.5 text-slate-400 hover:bg-slate-800 hover:text-slate-100 transition-colors"
                title="Hide sidebar"
                aria-label="Hide sidebar"
              >
                <PanelLeftClose className="h-4 w-4" />
              </button>
            )}
            <button
              onClick={closeDrawer}
              className="grid size-11 shrink-0 place-items-center rounded-md text-slate-400 hover:bg-slate-800 hover:text-slate-100 md:hidden"
              aria-label="Close navigation"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* Integrated Comment Mode Controls */}
        <div
          data-comment-ui="true"
          className="space-y-1 rounded-lg bg-slate-900/90 border border-slate-800 p-1"
        >
          <div className="flex items-center gap-1.5">
            <button
              onClick={() => {
                onToggleCommentMode()
                closeDrawer()
              }}
              title="Toggle Comment Mode (Alt+C)"
              className={`flex-1 inline-flex items-center justify-center gap-1.5 rounded-md px-2 py-1.5 text-[11px] font-medium transition-colors ${
                commentMode
                  ? 'bg-cyan-400 text-slate-950 font-semibold'
                  : 'text-slate-200 hover:bg-slate-800'
              }`}
            >
              <MessageSquarePlus className="h-3.5 w-3.5 shrink-0" />
              <span>{commentMode ? 'Commenting' : 'Comment'}</span>
            </button>

            <button
              onClick={onTogglePins}
              title={showPins ? 'Hide DOM pins' : 'Show DOM pins'}
              className={`shrink-0 rounded-md p-1.5 transition-colors ${
                showPins || commentMode
                  ? 'text-cyan-300 bg-cyan-500/15'
                  : 'text-slate-400 hover:bg-slate-800 hover:text-slate-200'
              }`}
            >
              {showPins || commentMode ? <Eye className="h-3.5 w-3.5" /> : <EyeOff className="h-3.5 w-3.5" />}
            </button>
          </div>

          {/* Active comment set file: own row so the name has room; long names truncate with a tooltip */}
          <button
            onClick={() => {
              onToggleCommentsDrawer()
              closeDrawer()
            }}
            title={`Open comments drawer (${activeCommentSetName}.json)`}
            className={`w-full min-w-0 flex items-center justify-between gap-2 rounded-md px-2 py-1.5 text-[11px] font-medium transition-colors ${
              commentsDrawerOpen
                ? 'bg-slate-700 text-white'
                : 'bg-slate-800/80 text-slate-200 hover:bg-slate-700'
            }`}
          >
            <span className="min-w-0 truncate font-mono text-[10px]" title={`${activeCommentSetName}.json`}>
              {activeCommentSetName}.json
            </span>
            <span
              className={`shrink-0 rounded-full px-1.5 py-px text-[10px] font-bold tabular-nums ${
                openCommentCount > 0 ? 'bg-cyan-400 text-slate-950' : 'bg-slate-700 text-slate-300'
              }`}
            >
              {openCommentCount}
            </span>
          </button>
        </div>
      </div>

      <nav aria-label="Dashboard" className="flex-1 space-y-1 p-3 md:overflow-y-auto">
        {NAV_ITEMS.map((item) => {
          const Icon = item.icon
          const active = activeTab === item.id
          const badge =
            item.badgeKey === 'sessions'
              ? sessionCount
              : item.badgeKey === 'docker'
                ? runningContainers
                : item.badgeKey === 'threads'
                  ? threadCount
                  : null

          const children = (NAV_SECTIONS as Partial<Record<NavTab, (typeof NAV_SECTIONS)['brain']>>)[item.id] ?? null
          if (children) {
            return (
              <div key={item.id}>
                <button
                  onClick={() => {
                    onSelect(item.id)
                    closeDrawer()
                  }}
                  className={`w-full flex min-h-11 md:min-h-0 items-center justify-between rounded-lg px-3 py-2 text-sm font-medium transition-colors border border-transparent ${
                    active ? 'text-cyan-300' : 'text-slate-300 hover:bg-slate-900 hover:text-slate-100'
                  }`}
                >
                  <span className="flex items-center gap-2.5">
                    <Icon className="h-4 w-4 shrink-0" />
                    {item.label}
                  </span>
                  {badge !== null && badge > 0 && (
                    <span className="rounded-full bg-slate-800 px-2 py-0.5 text-[11px] tabular-nums text-slate-300">
                      {badge}
                    </span>
                  )}
                </button>
                <ul className="ml-5 mt-0.5 space-y-0.5 border-l border-slate-800 pl-2">
                  {children.map((child) => {
                    const ChildIcon = child.icon
                    const childActive = active && activeSection === child.id
                    const count = sectionCounts[child.id]
                    return (
                      <li key={child.id}>
                        <button
                          aria-current={childActive ? 'page' : undefined}
                          onClick={() => {
                            onSelectSection(item.id, child.id)
                            closeDrawer()
                          }}
                          className={`w-full flex min-h-11 md:min-h-0 items-center justify-between gap-2.5 rounded-lg px-3 py-1.5 text-sm font-medium transition-colors ${
                            childActive
                              ? 'bg-cyan-500/15 text-cyan-300 border border-cyan-500/30'
                              : 'text-slate-300 hover:bg-slate-900 hover:text-slate-100 border border-transparent'
                          }`}
                        >
                          <span className="flex items-center gap-2.5">
                            <ChildIcon className="h-4 w-4 shrink-0" />
                            {child.label}
                          </span>
                          {count !== undefined && (
                            <span className="rounded-full bg-slate-800 px-2 py-0.5 text-[11px] tabular-nums text-slate-300">
                              {count}
                            </span>
                          )}
                        </button>
                      </li>
                    )
                  })}
                </ul>
              </div>
            )
          }

          return (
            <button
              key={item.id}
              aria-current={active ? 'page' : undefined}
              onClick={() => {
                onSelect(item.id)
                closeDrawer()
              }}
              className={`w-full flex min-h-11 md:min-h-0 items-center justify-between rounded-lg px-3 py-2 text-sm font-medium transition-colors ${
                active
                  ? 'bg-cyan-500/15 text-cyan-300 border border-cyan-500/30'
                  : 'text-slate-300 hover:bg-slate-900 hover:text-slate-100 border border-transparent'
              }`}
            >
              <span className="flex items-center gap-2.5">
                <Icon className="h-4 w-4 shrink-0" />
                {item.label}
              </span>
              {badge !== null && badge > 0 && (
                <span className="rounded-full bg-slate-800 px-2 py-0.5 text-[11px] tabular-nums text-slate-300">
                  {badge}
                </span>
              )}
            </button>
          )
        })}
      </nav>

      <div className="p-3 border-t border-slate-800/80 space-y-2 text-xs">
        {/* Theme & Accent Switcher */}
        <div className="flex items-center justify-between rounded-lg bg-slate-900/70 px-2.5 py-2 border border-slate-800/70">
          <div className="flex items-center gap-1.5">
            {ACCENT_SWATCHES.map((sw) => {
              const selected = accentColor === sw.id
              return (
                <button
                  key={sw.id}
                  onClick={() => onChangeAccentColor(sw.id)}
                  title={`${sw.label} accent`}
                  aria-label={`${sw.label} accent`}
                  className={`h-4 w-4 rounded-full transition-transform ${
                    selected ? 'scale-115 ring-2 ring-slate-100 ring-offset-1 ring-offset-slate-900' : 'opacity-65 hover:opacity-100'
                  }`}
                  style={{ backgroundColor: sw.dot }}
                />
              )
            })}
          </div>
          <div className="inline-flex items-center rounded-md bg-slate-950 border border-slate-800 p-0.5">
            <button
              onClick={() => onChangeThemeMode('dark')}
              title="Dark mode"
              className={`rounded px-1.5 py-1 transition-colors ${
                themeMode === 'dark' ? 'bg-slate-800 text-slate-100' : 'text-slate-500 hover:text-slate-300'
              }`}
            >
              <Moon className="h-3 w-3" />
            </button>
            <button
              onClick={() => onChangeThemeMode('light')}
              title="Light mode"
              className={`rounded px-1.5 py-1 transition-colors ${
                themeMode === 'light' ? 'bg-slate-800 text-slate-100' : 'text-slate-500 hover:text-slate-300'
              }`}
            >
              <Sun className="h-3 w-3" />
            </button>
          </div>
        </div>

        {/* Text size: touch screens only (desktop sizes never change) */}
        <div className="hidden items-center justify-between rounded-lg border border-slate-800/70 bg-slate-900/70 px-2.5 py-1.5 [@media(hover:none)_and_(pointer:coarse)]:flex">
          <span className="text-slate-400">Text size</span>
          <div role="radiogroup" aria-label="Text size" className="inline-flex items-center rounded-md border border-slate-800 bg-slate-950 p-0.5">
            {TEXT_SIZES.map((t) => (
              <button
                key={t.id}
                role="radio"
                aria-checked={textSize === t.id}
                aria-label={t.label}
                title={t.label}
                onClick={() => onChangeTextSize(t.id)}
                className={`grid h-9 w-10 place-items-center rounded font-semibold leading-none transition-colors ${
                  textSize === t.id ? 'bg-slate-800 text-slate-100' : 'text-slate-500 hover:text-slate-300'
                }`}
              >
                <span style={{ fontSize: t.id === 'compact' ? 12 : t.id === 'comfortable' ? 15 : 18 }}>A</span>
              </button>
            ))}
          </div>
        </div>

        <div className="flex items-center justify-between rounded-lg bg-slate-900/70 px-3 py-2 border border-slate-800/70">
          <span className="text-slate-400">Live Stream</span>
          <span className={`flex items-center gap-1.5 font-medium ${wsConnected ? 'text-emerald-400' : 'text-amber-400'}`}>
            <span className={`h-2 w-2 rounded-full ${wsConnected ? 'bg-emerald-400 animate-pulse' : 'bg-amber-400'}`} />
            {wsConnected ? 'Connected' : 'Reconnecting'}
          </span>
        </div>
        <div className="flex items-center justify-between rounded-lg bg-slate-900/70 px-3 py-2 border border-slate-800/70">
          <span className="flex items-center gap-1.5 text-slate-400">
            <ShieldCheck className="h-3.5 w-3.5" />
            Tailscale
          </span>
          <span className="flex items-center gap-1.5">
            {pingMs !== null && (
              <span
                className={`font-mono text-[11px] tabular-nums ${
                  pingMs < 80 ? 'text-slate-400' : pingMs < 250 ? 'text-amber-400' : 'text-rose-400'
                }`}
                title="Round trip from this browser to the dashboard (median of the last 3 pings, every 10s)"
              >
                {pingMs} ms
              </span>
            )}
            <span className={`font-medium ${tailscale?.running ? 'text-emerald-400' : 'text-slate-400'}`}>
              {tailscale?.running ? 'Online' : tailscale?.backend_state ?? 'Checking'}
            </span>
          </span>
        </div>
      </div>
    </div>
  )

  return (
    <>
      {!desktopHidden && <aside className="hidden md:block shrink-0">{content}</aside>}
      <dialog
        ref={drawerDialogRef}
        data-comment-ui="true"
        aria-label="Navigation"
        aria-modal="true"
        onCancel={(event) => {
          event.preventDefault()
          closeDrawer()
        }}
        onClick={(event) => {
          if (event.target === event.currentTarget) closeDrawer()
        }}
        className={`aod-drawer-dialog fixed inset-y-0 left-0 m-0 h-[var(--dashboard-height,100dvh)] max-h-none w-64 max-w-[calc(100%-2rem)] overflow-y-auto overscroll-contain bg-slate-950 text-slate-100 ${
          desktopHidden ? '' : 'md:hidden'
        }`}
      >
        {drawerMounted && content}
      </dialog>
    </>
  )
}
