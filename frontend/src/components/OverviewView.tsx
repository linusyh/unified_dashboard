import { ArrowDown, ArrowUp, Bot, Box, Cpu, HardDrive, Microchip, Terminal } from 'lucide-react'
import { formatBytes, formatUptime } from '../api/client'
import type {
  DockerListResponse,
  HarnessStatus,
  NavTab,
  SystemSnapshot,
  TmuxSession,
} from '../types/api'

interface OverviewViewProps {
  snapshot: SystemSnapshot | null
  cpuHistory: number[]
  memHistory: number[]
  harnesses: HarnessStatus[]
  docker: DockerListResponse | null
  sessions: TmuxSession[]
  onNavigate: (tab: NavTab) => void
  onStartHarnessChat: (harnessId: string) => void
  onOpenHarnessTerminal: (harnessId: string, mode: 'cli' | 'login') => void
  onAttachSession: (name: string) => void
}

function Sparkline({ data, color }: { data: number[]; color: string }) {
  if (data.length < 2) return null
  const width = 120
  const height = 28
  const points = data
    .map((v, i) => {
      const x = (i / (data.length - 1)) * width
      const y = height - (Math.max(0, Math.min(100, v)) / 100) * height
      return `${x.toFixed(1)},${y.toFixed(1)}`
    })
    .join(' ')

  return (
    <svg width={width} height={height} className="overflow-visible">
      <polyline
        fill="none"
        stroke={color}
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        points={points}
      />
    </svg>
  )
}

export function OverviewView({
  snapshot,
  cpuHistory,
  memHistory,
  harnesses,
  docker,
  sessions,
  onNavigate,
  onStartHarnessChat,
  onOpenHarnessTerminal,
  onAttachSession,
}: OverviewViewProps) {
  const primaryGpu = snapshot?.gpus?.[0]
  const rootDisk = snapshot?.disks?.find((d) => d.mountpoint === '/') ?? snapshot?.disks?.[0]
  const runningContainers = docker?.containers.filter((c) => c.status === 'running').length ?? 0

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">Mission Control</h1>
          <p className="text-xs text-slate-400">
            {snapshot
              ? `${snapshot.host.hostname} · ${snapshot.host.release} · Uptime ${formatUptime(snapshot.host.uptime_seconds)} · Load ${snapshot.host.load_avg.join(' / ')}`
              : 'Connecting to live host telemetry...'}
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <button
            onClick={() => onNavigate('terminal')}
            className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/15 border border-cyan-500/30 px-3 py-1.5 text-xs font-medium text-cyan-300 hover:bg-cyan-500/25 transition-colors"
          >
            <Terminal className="h-3.5 w-3.5" />
            Open Terminal
          </button>
        </div>
      </div>

      {/* KPI Row */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span className="flex items-center gap-1.5"><Cpu className="h-3.5 w-3.5 text-cyan-400" /> CPU</span>
            <span>{snapshot ? `${snapshot.cpu.logical_cores} threads` : '--'}</span>
          </div>
          <div className="mt-2 flex items-end justify-between">
            <div className="text-2xl font-semibold tabular-nums text-slate-100">
              {snapshot ? `${snapshot.cpu.percent.toFixed(1)}%` : '--'}
            </div>
            <Sparkline data={cpuHistory} color="var(--color-cyan-400)" />
          </div>
        </div>

        <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span className="flex items-center gap-1.5"><HardDrive className="h-3.5 w-3.5 text-emerald-400" /> Memory</span>
            <span>
              {snapshot ? `${formatBytes(snapshot.memory.used_bytes)} / ${formatBytes(snapshot.memory.total_bytes)}` : '--'}
            </span>
          </div>
          <div className="mt-2 flex items-end justify-between">
            <div className="text-2xl font-semibold tabular-nums text-slate-100">
              {snapshot ? `${snapshot.memory.percent.toFixed(1)}%` : '--'}
            </div>
            <Sparkline data={memHistory} color="var(--color-emerald-400)" />
          </div>
        </div>

        <div
          onClick={() => onNavigate('system')}
          className="rounded-xl bg-slate-900/75 border border-slate-800/80 hover:border-slate-700 p-4 cursor-pointer transition-colors"
          title="Open System Health to view all GPUs"
        >
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span className="flex shrink-0 items-center gap-1.5 whitespace-nowrap">
              <Microchip className="h-3.5 w-3.5 text-violet-400" />
              {primaryGpu
                ? snapshot && snapshot.gpus.length > 1
                  ? `GPUs (${snapshot.gpus.length})`
                  : 'GPU'
                : 'Root Disk'}
            </span>
            <span
              className="ml-2 min-w-0 truncate max-w-[65%]"
              title={primaryGpu ? primaryGpu.name : rootDisk?.mountpoint ?? undefined}
            >
              {primaryGpu ? primaryGpu.name : rootDisk?.mountpoint ?? '--'}
            </span>
          </div>
          <div className="mt-2 flex items-end justify-between">
            <div className="text-2xl font-semibold tabular-nums text-slate-100">
              {primaryGpu
                ? `${primaryGpu.utilization_percent ?? 0}%`
                : rootDisk
                  ? `${rootDisk.percent}%`
                  : '--'}
            </div>
            <div className="text-xs tabular-nums text-slate-400 text-right">
              {primaryGpu ? (
                <>
                  <div>{Math.round(primaryGpu.memory_used_mb)} / {Math.round(primaryGpu.memory_total_mb)} MB</div>
                  {primaryGpu.temperature_c !== null && <div>{primaryGpu.temperature_c}°C</div>}
                </>
              ) : rootDisk ? (
                <div>{formatBytes(rootDisk.free_bytes)} free</div>
              ) : null}
            </div>
          </div>
        </div>

        <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>Network I/O</span>
            <span>Live</span>
          </div>
          <div className="mt-2 space-y-1.5">
            <div className="flex items-center justify-between text-sm tabular-nums">
              <span className="flex items-center gap-1 text-emerald-400 text-xs"><ArrowDown className="h-3.5 w-3.5" /> RX</span>
              <span className="font-medium text-slate-100">{snapshot ? `${formatBytes(snapshot.network.rx_bytes_per_sec)}/s` : '--'}</span>
            </div>
            <div className="flex items-center justify-between text-sm tabular-nums">
              <span className="flex items-center gap-1 text-cyan-400 text-xs"><ArrowUp className="h-3.5 w-3.5" /> TX</span>
              <span className="font-medium text-slate-100">{snapshot ? `${formatBytes(snapshot.network.tx_bytes_per_sec)}/s` : '--'}</span>
            </div>
          </div>
        </div>
      </div>

      {/* Main Split Grid */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
        {/* Harness Auth & Quick Launch */}
        <div className="lg:col-span-2 rounded-xl bg-slate-900/75 border border-slate-800/80 p-4">
          <div className="flex items-center justify-between mb-4">
            <h2 className="flex items-center gap-2 text-sm font-semibold text-slate-100">
              <Bot className="h-4 w-4 text-cyan-400" />
              AI Agent Harnesses
            </h2>
            <button onClick={() => onNavigate('harnesses')} className="text-xs text-cyan-400 hover:underline">
              Manage all
            </button>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 2xl:grid-cols-4">
            {harnesses.map((h) => (
              <div key={h.id} className="min-w-0 rounded-lg bg-slate-950/70 border border-slate-800 p-3 flex flex-col justify-between gap-3">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1">
                    <span className="min-w-0 truncate font-medium text-sm text-slate-100" title={h.name}>{h.name}</span>
                    <span
                      title={h.status_label}
                      className={`max-w-full truncate rounded-full px-2 py-0.5 text-[10px] font-medium ${
                        h.authenticated
                          ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30'
                          : 'bg-amber-500/15 text-amber-300 border border-amber-500/30'
                      }`}
                    >
                      {h.status_label}
                    </span>
                  </div>
                  <div className="mt-1 text-[11px] text-slate-400 truncate" title={h.version || undefined}>
                    {h.version || 'Not detected'}
                  </div>
                  {(h.subscription || h.account) && (
                    <div
                      className="mt-1 text-[11px] text-slate-300 truncate"
                      title={[h.subscription, h.account].filter(Boolean).join(' · ')}
                    >
                      {[h.subscription, h.account].filter(Boolean).join(' · ')}
                    </div>
                  )}
                </div>

                <div className="flex gap-2">
                  <button
                    onClick={() => onStartHarnessChat(h.id)}
                    className="flex-1 rounded-md bg-cyan-500/15 hover:bg-cyan-500/25 border border-cyan-500/30 px-2 py-1.5 text-xs font-medium text-cyan-200 transition-colors"
                  >
                    Chat
                  </button>
                  {h.supports_terminal && (
                    <button
                      onClick={() => onOpenHarnessTerminal(h.id, h.authenticated ? 'cli' : 'login')}
                      className="rounded-md bg-slate-800 hover:bg-slate-700 px-2.5 py-1.5 text-xs font-medium text-slate-200 transition-colors"
                    >
                      {h.authenticated ? 'CLI' : 'Login'}
                    </button>
                  )}
                </div>
              </div>
            ))}
          </div>
        </div>

        {/* Active tmux & Docker summary */}
        <div className="space-y-4">
          <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4">
            <div className="flex items-center justify-between mb-3">
              <h2 className="flex items-center gap-2 text-sm font-semibold text-slate-100">
                <Terminal className="h-4 w-4 text-emerald-400" />
                Persistent tmux Sessions
              </h2>
              <button onClick={() => onNavigate('terminal')} className="text-xs text-cyan-400 hover:underline">
                Open
              </button>
            </div>
            {sessions.length === 0 ? (
              <p className="text-xs text-slate-500">No active tmux sessions yet. Launch one from Terminal or an Agent card.</p>
            ) : (
              <div className="space-y-2">
                {sessions.slice(0, 5).map((s) => (
                  <button
                    key={s.name}
                    onClick={() => onAttachSession(s.name)}
                    className="w-full flex items-center justify-between rounded-lg bg-slate-950/70 hover:bg-slate-800/80 border border-slate-800 px-3 py-2 text-left transition-colors"
                  >
                    <div className="min-w-0">
                      <div className="text-xs font-medium text-slate-100 truncate" title={s.name}>{s.name}</div>
                      <div className="text-[11px] text-slate-400 truncate">{s.current_command}</div>
                    </div>
                    <span className="text-[10px] text-cyan-400 shrink-0 ml-2">Attach →</span>
                  </button>
                ))}
              </div>
            )}
          </div>

          <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4">
            <div className="flex items-center justify-between mb-2">
              <h2 className="flex items-center gap-2 text-sm font-semibold text-slate-100">
                <Box className="h-4 w-4 text-sky-400" />
                Docker Engine
              </h2>
              <button onClick={() => onNavigate('docker')} className="text-xs text-cyan-400 hover:underline">
                Details
              </button>
            </div>
            {docker?.available ? (
              <div className="flex items-baseline justify-between">
                <div className="text-2xl font-semibold tabular-nums text-slate-100">
                  {runningContainers} <span className="text-xs font-normal text-slate-400">/ {docker.containers.length} running</span>
                </div>
              </div>
            ) : (
              <p className="text-xs text-amber-300/90">
                Docker daemon unreachable right now. Open Docker tab for setup hint.
              </p>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}
