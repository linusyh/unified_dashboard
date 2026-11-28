import {
  Activity,
  Bot,
  Box,
  Cpu,
  LayoutDashboard,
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
}

const NAV_ITEMS: Array<{ id: NavTab; label: string; icon: typeof LayoutDashboard; badgeKey?: 'sessions' | 'docker' }> = [
  { id: 'overview', label: 'Overview', icon: LayoutDashboard },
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
}: SidebarProps) {
  const content = (
    <div className="flex h-full flex-col bg-slate-950 border-r border-slate-800/80 w-64">
      <div className="flex items-center justify-between px-4 py-4 border-b border-slate-800/80">
        <div className="flex items-center gap-2.5">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-cyan-500/15 border border-cyan-500/30 text-cyan-400">
            <Activity className="h-4 w-4" />
          </div>
          <div>
            <div className="text-sm font-semibold tracking-tight text-slate-100">Agent Ops</div>
            <div className="text-[11px] text-slate-400">CachyOS · Phase 1</div>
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

      <nav className="flex-1 space-y-1 p-3 overflow-y-auto">
        {NAV_ITEMS.map((item) => {
          const Icon = item.icon
          const active = activeTab === item.id
          const badge =
            item.badgeKey === 'sessions'
              ? sessionCount
              : item.badgeKey === 'docker'
                ? runningContainers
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
              <span>Unified Agent Chat</span>
              <span className="text-[10px] text-slate-600">Phase 2</span>
            </div>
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
