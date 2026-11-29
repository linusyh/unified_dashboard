import { Check, Copy, Cpu, HardDrive, Microchip, Shield, Thermometer } from 'lucide-react'
import { useState } from 'react'
import { formatBytes, formatUptime } from '../api/client'
import type { SystemSnapshot, TailscaleStatus } from '../types/api'

interface SystemViewProps {
  snapshot: SystemSnapshot | null
  tailscale: TailscaleStatus | null
}

export function SystemView({ snapshot, tailscale }: SystemViewProps) {
  const [copied, setCopied] = useState(false)
  const serveCmd = 'tailscale serve --bg http://127.0.0.1:8420'

  const copyServeCmd = () => {
    navigator.clipboard.writeText(serveCmd)
    setCopied(true)
    setTimeout(() => setCopied(false), 1800)
  }

  if (!snapshot) {
    return <div className="text-sm text-slate-400">Loading live host telemetry...</div>
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold tracking-tight text-slate-100">
          System Health <span className="text-slate-500">/</span> Health
        </h1>
        <p className="text-xs text-slate-400">
          {snapshot.host.hostname} ({snapshot.host.system} {snapshot.host.release}, {snapshot.host.machine}) · Uptime{' '}
          {formatUptime(snapshot.host.uptime_seconds)}
        </p>
      </div>

      {/* Tailscale Card */}
      <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex items-center gap-2.5">
            <Shield className={`h-5 w-5 ${tailscale?.running ? 'text-emerald-400' : 'text-amber-400'}`} />
            <div>
              <div className="text-sm font-semibold text-slate-100">
                Tailscale Private VPN —{' '}
                <span className={tailscale?.running ? 'text-emerald-400' : 'text-amber-400'}>
                  {tailscale?.backend_state ?? 'Unknown'}
                </span>
              </div>
              <div className="text-xs text-slate-400">
                {tailscale?.dns_name
                  ? `${tailscale.dns_name} (${tailscale.tailscale_ips.join(', ')})`
                  : tailscale?.hint}
              </div>
            </div>
          </div>

          <button
            onClick={copyServeCmd}
            className="inline-flex items-center gap-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-3 py-1.5 text-xs font-mono text-slate-200 transition-colors self-start"
          >
            {copied ? <Check className="h-3.5 w-3.5 text-emerald-400" /> : <Copy className="h-3.5 w-3.5" />}
            {serveCmd}
          </button>
        </div>
        {tailscale?.serve_status && (
          <pre className="mt-3 rounded-lg bg-slate-950 p-3 text-[11px] font-mono text-slate-300 overflow-x-auto border border-slate-800">
            {tailscale.serve_status}
          </pre>
        )}
      </div>

      {/* CPU Per-Core + Memory/Swap */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4">
          <div className="flex items-center justify-between mb-3">
            <h2 className="flex items-center gap-2 text-sm font-semibold text-slate-100">
              <Cpu className="h-4 w-4 text-cyan-400" />
              CPU Utilization ({snapshot.cpu.percent.toFixed(1)}%)
            </h2>
            <span className="text-xs text-slate-400 tabular-nums">
              {snapshot.cpu.physical_cores}C / {snapshot.cpu.logical_cores}T
              {snapshot.cpu.freq_mhz ? ` · ${snapshot.cpu.freq_mhz} MHz` : ''}
            </span>
          </div>
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
            {snapshot.cpu.per_core.map((pct, idx) => (
              <div key={idx} className="rounded-md bg-slate-950/70 border border-slate-800/80 p-2">
                <div className="flex items-center justify-between text-[11px] tabular-nums">
                  <span className="text-slate-400">Core {idx}</span>
                  <span className="text-slate-200">{pct.toFixed(0)}%</span>
                </div>
                <div className="mt-1.5 h-1.5 rounded-full bg-slate-800 overflow-hidden">
                  <div
                    className={`h-full rounded-full transition-all duration-300 ${
                      pct > 85 ? 'bg-rose-400' : pct > 60 ? 'bg-amber-400' : 'bg-cyan-400'
                    }`}
                    style={{ width: `${Math.min(100, pct)}%` }}
                  />
                </div>
              </div>
            ))}
          </div>
        </div>

        <div className="space-y-4">
          <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4 space-y-4">
            <h2 className="text-sm font-semibold text-slate-100">Memory &amp; Swap</h2>
            <div>
              <div className="flex justify-between text-xs mb-1.5 tabular-nums">
                <span className="text-slate-300">RAM</span>
                <span className="text-slate-400">
                  {formatBytes(snapshot.memory.used_bytes)} / {formatBytes(snapshot.memory.total_bytes)} ({snapshot.memory.percent}%)
                </span>
              </div>
              <div className="h-2 rounded-full bg-slate-800 overflow-hidden">
                <div className="h-full bg-emerald-400 rounded-full transition-all" style={{ width: `${snapshot.memory.percent}%` }} />
              </div>
            </div>
            <div>
              <div className="flex justify-between text-xs mb-1.5 tabular-nums">
                <span className="text-slate-300">Swap</span>
                <span className="text-slate-400">
                  {formatBytes(snapshot.swap.used_bytes)} / {formatBytes(snapshot.swap.total_bytes)} ({snapshot.swap.percent}%)
                </span>
              </div>
              <div className="h-2 rounded-full bg-slate-800 overflow-hidden">
                <div className="h-full bg-sky-400 rounded-full transition-all" style={{ width: `${snapshot.swap.percent}%` }} />
              </div>
            </div>
          </div>

          {snapshot.gpus.length > 0 && (
            <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4 space-y-3">
              <h2 className="flex items-center gap-2 text-sm font-semibold text-slate-100">
                <Microchip className="h-4 w-4 text-violet-400" />
                GPU Telemetry
              </h2>
              {snapshot.gpus.map((gpu) => (
                <div key={gpu.index} className="rounded-lg bg-slate-950/70 border border-slate-800 p-3 space-y-2">
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <span className="flex items-center gap-1.5 min-w-0">
                      {gpu.vendor && (
                        <span
                          className={`rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase border shrink-0 ${
                            gpu.vendor === 'amd'
                              ? 'bg-rose-500/15 text-rose-300 border-rose-500/30'
                              : 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30'
                          }`}
                        >
                          {gpu.vendor}
                        </span>
                      )}
                      <span className="font-medium text-slate-100 truncate">{gpu.name}</span>
                    </span>
                    <span className="tabular-nums text-slate-400 shrink-0">
                      {gpu.temperature_c !== null ? `${gpu.temperature_c}°C` : ''}
                      {gpu.power_draw_w !== null
                        ? ` · ${gpu.power_draw_w < 10 ? gpu.power_draw_w.toFixed(1) : gpu.power_draw_w.toFixed(0)}W`
                        : ''}
                    </span>
                  </div>
                  <div className="grid grid-cols-2 gap-3 text-xs tabular-nums">
                    <div>
                      <div className="text-slate-400 mb-1">Core: {gpu.utilization_percent ?? 0}%</div>
                      <div className="h-1.5 rounded-full bg-slate-800 overflow-hidden">
                        <div className="h-full bg-violet-400" style={{ width: `${gpu.utilization_percent ?? 0}%` }} />
                      </div>
                    </div>
                    <div>
                      <div className="text-slate-400 mb-1">
                        VRAM: {Math.round(gpu.memory_used_mb)} / {Math.round(gpu.memory_total_mb)} MB
                      </div>
                      <div className="h-1.5 rounded-full bg-slate-800 overflow-hidden">
                        <div className="h-full bg-fuchsia-400" style={{ width: `${gpu.memory_percent}%` }} />
                      </div>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

      {/* Disks + Temperatures */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4">
          <h2 className="flex items-center gap-2 text-sm font-semibold text-slate-100 mb-3">
            <HardDrive className="h-4 w-4 text-amber-400" />
            Disks
          </h2>
          <div className="space-y-3">
            {snapshot.disks.map((d) => (
              <div key={d.mountpoint} className="text-xs">
                <div className="flex justify-between mb-1 tabular-nums">
                  <span className="font-mono text-slate-200">{d.mountpoint} <span className="text-slate-500">({d.fstype})</span></span>
                  <span className="text-slate-400">
                    {formatBytes(d.used_bytes)} / {formatBytes(d.total_bytes)} ({d.percent}%)
                  </span>
                </div>
                <div className="h-1.5 rounded-full bg-slate-800 overflow-hidden">
                  <div className="h-full bg-amber-400" style={{ width: `${d.percent}%` }} />
                </div>
              </div>
            ))}
          </div>
        </div>

        <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4">
          <h2 className="flex items-center gap-2 text-sm font-semibold text-slate-100 mb-3">
            <Thermometer className="h-4 w-4 text-rose-400" />
            Sensors &amp; Top Processes
          </h2>
          {snapshot.temperatures.length > 0 && (
            <div className="flex flex-wrap gap-2 mb-4">
              {snapshot.temperatures.slice(0, 6).map((t, i) => (
                <span key={i} className="rounded-md bg-slate-950 border border-slate-800 px-2 py-1 text-[11px] tabular-nums text-slate-300">
                  {t.label}: <span className="text-rose-300 font-medium">{t.current_c}°C</span>
                </span>
              ))}
            </div>
          )}
          <div className="overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="text-left text-slate-500 border-b border-slate-800">
                  <th className="py-1.5 font-medium">PID</th>
                  <th className="py-1.5 font-medium">Process</th>
                  <th className="py-1.5 font-medium text-right">CPU</th>
                  <th className="py-1.5 font-medium text-right">MEM</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60 tabular-nums">
                {snapshot.top_processes.map((p) => (
                  <tr key={p.pid} className="text-slate-300">
                    <td className="py-1.5 font-mono text-slate-500">{p.pid}</td>
                    <td className="py-1.5 truncate max-w-[180px]">{p.name}</td>
                    <td className="py-1.5 text-right text-cyan-300">{p.cpu_percent.toFixed(1)}%</td>
                    <td className="py-1.5 text-right text-emerald-300">{p.memory_percent.toFixed(1)}%</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  )
}
