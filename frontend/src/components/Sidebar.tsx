import {
  Activity,
  Bot,
  Box,
  Cpu,
  Eye,
  EyeOff,
  LayoutDashboard,
  MessageSquare,
  MessageSquarePlus,
  ShieldCheck,
  Terminal,
  X,
} from 'lucide-react'
import type { NavTab, TailscaleStatus } from '../types/api'

interface SidebarProps {
  activeTab: NavTab
  onSelect: (tab: NavTab) => void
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
}

const NAV_ITEMS: Array<{ id: NavTab; label: string; icon: typeof LayoutDashboard; badgeKey?: 'sessions' | 'docker' | 'threads' }> = [
  { id: 'overview', label: 'Overview', icon: LayoutDashboard },
  { id: 'chat', label: 'Unified Chat', icon: MessageSquare, badgeKey: 'threads' },
  { id: 'terminal', label: 'Terminal (tmux)', icon: Terminal, badgeKey: 'sessions' },
  { id: 'harnesses', label: 'Agents & Auth', icon: Bot },
  { id: 'docker', label: 'Docker', icon: Box, badgeKey: 'docker' },
  { id: 'system', label: 'System Health', icon: Cpu },
]

export function Sidebar({
  activeTab,
  onSelect,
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
}: SidebarProps) {
  const content = (
    <div className="flex h-full flex-col bg-slate-950 border-r border-slate-800/80 w-64">
      <div className="px-4 py-3.5 border-b border-slate-800/80 space-y-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2.5">
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-cyan-500/15 border border-cyan-500/30 text-cyan-400">
              <Activity className="h-4 w-4" />
            </div>
            <div>
              <div className="text-sm font-semibold tracking-tight text-slate-100">Agent Ops</div>
              <div className="text-[11px] text-slate-400">CachyOS · Phase 2</div>
            </div>
          </div>
          <button
            onClick={onCloseMobile}
            className="md:hidden rounded-md p-1.5 text-slate-400 hover:bg-slate-800 hover:text-slate-100"
            aria-label="Close navigation"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Integrated Comment Mode Controls */}
        <div
          data-comment-ui="true"
          className="flex items-center gap-1.5 rounded-lg bg-slate-900/90 border border-slate-800 p-1"
        >
          <button
            onClick={onToggleCommentMode}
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
            className={`rounded-md p-1.5 transition-colors ${
              showPins || commentMode
                ? 'text-cyan-300 bg-cyan-500/15'
                : 'text-slate-400 hover:bg-slate-800 hover:text-slate-200'
            }`}
          >
            {showPins || commentMode ? <Eye className="h-3.5 w-3.5" /> : <EyeOff className="h-3.5 w-3.5" />}
          </button>

          <button
            onClick={onToggleCommentsDrawer}
            title={`Open comments drawer (${activeCommentSetName}.json)`}
            className={`inline-flex items-center gap-1 rounded-md px-2 py-1.5 text-[11px] font-medium transition-colors ${
              commentsDrawerOpen
                ? 'bg-slate-700 text-white'
                : 'bg-slate-800/80 text-slate-200 hover:bg-slate-700'
            }`}
          >
            <span className="font-mono text-[10px] max-w-[54px] truncate">{activeCommentSetName}</span>
            <span
              className={`rounded-full px-1.5 py-0.2 text-[10px] font-bold tabular-nums ${
                openCommentCount > 0 ? 'bg-cyan-400 text-slate-950' : 'bg-slate-700 text-slate-300'
              }`}
            >
              {openCommentCount}
            </span>
          </button>
        </div>
      </div>

      <nav className="flex-1 space-y-1 p-3 overflow-y-auto">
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

          return (
            <button
              key={item.id}
              onClick={() => {
                onSelect(item.id)
                onCloseMobile()
              }}
              className={`w-full flex items-center justify-between rounded-lg px-3 py-2 text-sm font-medium transition-colors ${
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

        <div className="pt-4 mt-4 border-t border-slate-800/70 px-2">
          <div className="text-[10px] font-semibold uppercase tracking-wider text-slate-500 mb-2">
            Coming Next
          </div>
          <div className="space-y-1.5 text-xs text-slate-500">
            <div className="flex items-center justify-between rounded-md bg-slate-900/40 px-2.5 py-1.5 border border-slate-800/50">
              <span>Shared Brain &amp; MCP</span>
              <span className="text-[10px] text-slate-600">Phase 3</span>
            </div>
          </div>
        </div>
      </nav>

      <div className="p-3 border-t border-slate-800/80 space-y-2 text-xs">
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
          <span className={`font-medium ${tailscale?.running ? 'text-emerald-400' : 'text-slate-400'}`}>
            {tailscale?.running ? 'Online' : tailscale?.backend_state ?? 'Checking'}
          </span>
        </div>
      </div>
    </div>
  )

  return (
    <>
      <aside className="hidden md:block shrink-0">{content}</aside>
      {mobileOpen && (
        <div className="fixed inset-0 z-50 flex md:hidden">
          <div className="fixed inset-0 bg-black/70 backdrop-blur-xs" onClick={onCloseMobile} />
          <div className="relative z-10">{content}</div>
        </div>
      )}
    </>
  )
}
