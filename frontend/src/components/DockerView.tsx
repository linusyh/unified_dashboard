import { AlertTriangle, Box, Play, RefreshCw, RotateCcw, ScrollText, Square } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { api, formatBytes, wsUrl } from '../api/client'
import type { DockerContainer, DockerListResponse, DockerStats } from '../types/api'

interface DockerViewProps {
  docker: DockerListResponse | null
  onRefresh: () => void
}

export function DockerView({ docker, onRefresh }: DockerViewProps) {
  const [selected, setSelected] = useState<DockerContainer | null>(null)
  const [logs, setLogs] = useState<string[]>([])
  const [logFilter, setLogFilter] = useState('')
  const [busyId, setBusyId] = useState<string | null>(null)
  const [stats, setStats] = useState<DockerStats | null>(null)
  const [errorMsg, setErrorMsg] = useState<string | null>(null)
  const logEndRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    if (!selected) {
      setLogs([])
      setStats(null)
      return
    }

    setLogs([])
    const ansiRe = /\x1b\[[0-9;]*[a-zA-Z]/g
    const ws = new WebSocket(wsUrl(`/ws/docker/${encodeURIComponent(selected.id)}/logs?tail=250`))
    ws.onmessage = (evt) => {
      const cleaned = String(evt.data).replace(ansiRe, '')
      const lines = cleaned.split(/\r?\n/).filter((line) => line.length > 0)
      if (lines.length === 0) return
      setLogs((prev) => {
        const next = [...prev, ...lines]
        return next.length > 600 ? next.slice(-600) : next
      })
    }

    let cancelled = false
    if (selected.status === 'running') {
      api
        .dockerStats(selected.id)
        .then((s) => {
          if (!cancelled) setStats(s)
        })
        .catch(() => {})
    }

    return () => {
      cancelled = true
      ws.close()
    }
  }, [selected])

  useEffect(() => {
    logEndRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [logs])

  const triggerAction = async (c: DockerContainer, action: 'start' | 'stop' | 'restart') => {
    setBusyId(c.id)
    setErrorMsg(null)
    try {
      await api.dockerAction(c.id, action)
      onRefresh()
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err))
    } finally {
      setBusyId(null)
    }
  }

  const filteredLogs = logFilter
    ? logs.filter((l) => l.toLowerCase().includes(logFilter.toLowerCase()))
    : logs

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">Docker Containers</h1>
          <p className="text-xs text-slate-400">Inspect container lifecycle, live stats, and streaming logs via `/var/run/docker.sock`.</p>
        </div>
        <button
          onClick={onRefresh}
          className="inline-flex items-center gap-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-3 py-1.5 text-xs font-medium text-slate-200"
        >
          <RefreshCw className="h-3.5 w-3.5" />
          Refresh
        </button>
      </div>

      {errorMsg && (
        <div className="rounded-lg bg-rose-500/10 border border-rose-500/30 px-4 py-2.5 text-xs text-rose-200">
          {errorMsg}
        </div>
      )}

      {!docker?.available ? (
        <div className="rounded-xl bg-amber-500/10 border border-amber-500/30 p-5 space-y-2">
          <div className="flex items-center gap-2 text-sm font-semibold text-amber-200">
            <AlertTriangle className="h-4 w-4" />
            Docker Daemon Unavailable
          </div>
          <p className="text-xs text-amber-100/80">{docker?.hint}</p>
          {docker?.error && (
            <pre className="mt-2 rounded-lg bg-slate-950/90 p-3 text-[11px] font-mono text-slate-300 overflow-x-auto border border-slate-800">
              {docker.error}
            </pre>
          )}
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-6 xl:grid-cols-5">
          <div className="xl:col-span-3 rounded-xl bg-slate-900/75 border border-slate-800/80 overflow-hidden">
            {docker.containers.length === 0 ? (
              <div className="p-8 text-center text-sm text-slate-400">
                <Box className="h-8 w-8 mx-auto mb-2 text-slate-600" />
                No containers found on this host.
              </div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-xs">
                  <thead>
                    <tr className="text-left text-slate-400 bg-slate-950/60 border-b border-slate-800">
                      <th className="px-4 py-2.5 font-medium">Container</th>
                      <th className="px-4 py-2.5 font-medium">Status</th>
                      <th className="px-4 py-2.5 font-medium">Ports</th>
                      <th className="px-4 py-2.5 font-medium text-right">Actions</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/60">
                    {docker.containers.map((c) => {
                      const running = c.status === 'running'
                      const isSel = selected?.id === c.id
                      return (
                        <tr
                          key={c.id}
                          onClick={() => setSelected(c)}
                          className={`cursor-pointer transition-colors ${
                            isSel ? 'bg-cyan-500/10' : 'hover:bg-slate-800/40'
                          }`}
                        >
                          <td className="px-4 py-3">
                            <div className="font-medium text-slate-100">{c.name}</div>
                            <div className="text-[11px] font-mono text-slate-500 truncate max-w-[220px]">
                              {c.image} · {c.id}
                            </div>
                          </td>
                          <td className="px-4 py-3">
                            <span
                              className={`inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-[11px] font-medium ${
                                running
                                  ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30'
                                  : 'bg-slate-800 text-slate-400 border border-slate-700'
                              }`}
                            >
                              <span className={`h-1.5 w-1.5 rounded-full ${running ? 'bg-emerald-400' : 'bg-slate-500'}`} />
                              {c.status}
                            </span>
                          </td>
                          <td className="px-4 py-3 font-mono text-[11px] text-slate-400 max-w-[160px] truncate">
                            {c.ports.length > 0 ? c.ports.join(', ') : '—'}
                          </td>
                          <td className="px-4 py-3 text-right" onClick={(e) => e.stopPropagation()}>
                            <div className="inline-flex items-center gap-1">
                              {!running && (
                                <button
                                  disabled={busyId === c.id}
                                  onClick={() => triggerAction(c, 'start')}
                                  className="rounded-md p-1.5 text-emerald-400 hover:bg-emerald-500/15 disabled:opacity-40"
                                  title="Start"
                                >
                                  <Play className="h-3.5 w-3.5" />
                                </button>
                              )}
                              {running && (
                                <button
                                  disabled={busyId === c.id}
                                  onClick={() => triggerAction(c, 'stop')}
                                  className="rounded-md p-1.5 text-rose-400 hover:bg-rose-500/15 disabled:opacity-40"
                                  title="Stop"
                                >
                                  <Square className="h-3.5 w-3.5" />
                                </button>
                              )}
                              <button
                                disabled={busyId === c.id}
                                onClick={() => triggerAction(c, 'restart')}
                                className="rounded-md p-1.5 text-amber-300 hover:bg-amber-500/15 disabled:opacity-40"
                                title="Restart"
                              >
                                <RotateCcw className="h-3.5 w-3.5" />
                              </button>
                            </div>
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div className="xl:col-span-2 rounded-xl bg-slate-900/75 border border-slate-800/80 flex flex-col h-[520px]">
            <div className="flex items-center justify-between gap-2 px-4 py-3 border-b border-slate-800">
              <div className="flex items-center gap-2 min-w-0">
                <ScrollText className="h-4 w-4 text-cyan-400 shrink-0" />
                <span className="text-xs font-semibold text-slate-100 truncate">
                  {selected ? `Logs: ${selected.name}` : 'Select a container for live logs'}
                </span>
              </div>
              {selected && (
                <input
                  value={logFilter}
                  onChange={(e) => setLogFilter(e.target.value)}
                  placeholder="Filter logs..."
                  className="w-32 rounded-md bg-slate-950 border border-slate-800 px-2 py-1 text-xs text-slate-200 placeholder:text-slate-500 focus:outline-none focus:border-cyan-500"
                />
              )}
            </div>

            {stats && (
              <div className="flex items-center gap-4 px-4 py-2 text-[11px] tabular-nums bg-slate-950/60 border-b border-slate-800 text-slate-300">
                <span>CPU: <strong className="text-cyan-300">{stats.cpu_percent}%</strong></span>
                <span>
                  MEM: <strong className="text-emerald-300">{formatBytes(stats.memory_usage_bytes)}</strong> / {formatBytes(stats.memory_limit_bytes)} ({stats.memory_percent}%)
                </span>
              </div>
            )}

            <div className="flex-1 overflow-y-auto p-3 font-mono text-[11px] leading-relaxed text-slate-300 bg-slate-950/80">
              {!selected ? (
                <div className="h-full flex items-center justify-center text-slate-500">
                  Click any container row to stream stdout/stderr.
                </div>
              ) : filteredLogs.length === 0 ? (
                <div className="text-slate-500">Waiting for log output...</div>
              ) : (
                filteredLogs.map((line, i) => (
                  <div key={i} className="whitespace-pre-wrap break-all">
                    {line}
                  </div>
                ))
              )}
              <div ref={logEndRef} />
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
