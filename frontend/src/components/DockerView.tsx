import {
  AlertTriangle,
  Box,
  Database,
  HardDrive,
  Layers,
  LayoutGrid,
  List,
  Play,
  RefreshCw,
  RotateCcw,
  ScrollText,
  Square,
  Trash2,
  X,
} from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { api, formatBytes, wsUrl } from '../api/client'
import type {
  DockerContainer,
  DockerImage,
  DockerListResponse,
  DockerStats,
  DockerVolume,
} from '../types/api'

interface DockerViewProps {
  docker: DockerListResponse | null
  onRefresh: () => void
}

type DockerSubTab = 'containers' | 'images' | 'volumes'
type ViewMode = 'table' | 'grid'

export function DockerView({ docker, onRefresh }: DockerViewProps) {
  const [subTab, setSubTab] = useState<DockerSubTab>('containers')
  const [viewMode, setViewMode] = useState<ViewMode>(() => {
    const saved = localStorage.getItem('aod-docker-view')
    return saved === 'grid' || saved === 'table' ? saved : 'table'
  })

  const [images, setImages] = useState<DockerImage[]>([])
  const [volumes, setVolumes] = useState<DockerVolume[]>([])
  const [selected, setSelected] = useState<DockerContainer | null>(null)
  const [logs, setLogs] = useState<string[]>([])
  const [logFilter, setLogFilter] = useState('')
  const [busyId, setBusyId] = useState<string | null>(null)
  const [stats, setStats] = useState<DockerStats | null>(null)
  const [errorMsg, setErrorMsg] = useState<string | null>(null)
  const logEndRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    localStorage.setItem('aod-docker-view', viewMode)
  }, [viewMode])

  const refreshResources = useCallback(async () => {
    try {
      const [imgRes, volRes] = await Promise.all([api.dockerImages(), api.dockerVolumes()])
      if (imgRes.available) setImages(imgRes.images)
      if (volRes.available) setVolumes(volRes.volumes)
    } catch {
      // ignore
    }
  }, [])

  useEffect(() => {
    refreshResources()
  }, [refreshResources, docker])

  const refreshAll = () => {
    onRefresh()
    refreshResources()
  }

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

  const removeImage = async (img: DockerImage) => {
    setBusyId(img.id)
    setErrorMsg(null)
    try {
      await api.deleteDockerImage(img.id)
      await refreshResources()
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err))
    } finally {
      setBusyId(null)
    }
  }

  const removeVolume = async (vol: DockerVolume) => {
    setBusyId(vol.name)
    setErrorMsg(null)
    try {
      await api.deleteDockerVolume(vol.name)
      await refreshResources()
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err))
    } finally {
      setBusyId(null)
    }
  }

  const filteredLogs = logFilter
    ? logs.filter((l) => l.toLowerCase().includes(logFilter.toLowerCase()))
    : logs

  const containers = docker?.containers ?? []

  return (
    <div className="space-y-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">Docker</h1>
          <p className="text-xs text-slate-400">
            Manage containers, images, volumes, and streaming logs via `/var/run/docker.sock`.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {/* Sub-tabs */}
          <div className="inline-flex max-w-full flex-wrap items-center rounded-lg bg-slate-900 border border-slate-800 p-0.5 text-xs">
            {(
              [
                { id: 'containers', label: 'Containers', count: containers.length, icon: Box },
                { id: 'images', label: 'Images', count: images.length, icon: Layers },
                { id: 'volumes', label: 'Volumes', count: volumes.length, icon: Database },
              ] as const
            ).map((tab) => {
              const Icon = tab.icon
              const active = subTab === tab.id
              return (
                <button
                  key={tab.id}
                  onClick={() => {
                    setSubTab(tab.id)
                    if (tab.id !== 'containers') setSelected(null)
                  }}
                  className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1.5 font-medium transition-colors ${
                    active
                      ? 'bg-cyan-500/15 text-cyan-300 border border-cyan-500/30'
                      : 'text-slate-400 hover:text-slate-100 border border-transparent'
                  }`}
                >
                  <Icon className="h-3.5 w-3.5" />
                  <span>{tab.label}</span>
                  <span className="rounded-full bg-slate-800 px-1.5 text-[10px] tabular-nums text-slate-300">
                    {tab.count}
                  </span>
                </button>
              )
            })}
          </div>

          {/* Table / Grid toggle */}
          <div className="inline-flex items-center rounded-lg bg-slate-900 border border-slate-800 p-0.5">
            <button
              onClick={() => setViewMode('table')}
              title="Table view"
              className={`rounded-md p-1.5 transition-colors ${
                viewMode === 'table' ? 'bg-slate-800 text-cyan-300' : 'text-slate-400 hover:text-slate-100'
              }`}
            >
              <List className="h-3.5 w-3.5" />
            </button>
            <button
              onClick={() => setViewMode('grid')}
              title="Grid view"
              className={`rounded-md p-1.5 transition-colors ${
                viewMode === 'grid' ? 'bg-slate-800 text-cyan-300' : 'text-slate-400 hover:text-slate-100'
              }`}
            >
              <LayoutGrid className="h-3.5 w-3.5" />
            </button>
          </div>

          <button
            onClick={refreshAll}
            className="inline-flex items-center gap-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-3 py-1.5 text-xs font-medium text-slate-200"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            Refresh
          </button>
        </div>
      </div>

      {errorMsg && (
        <div className="flex items-center justify-between rounded-lg bg-rose-500/10 border border-rose-500/30 px-4 py-2.5 text-xs text-rose-200">
          <span>{errorMsg}</span>
          <button onClick={() => setErrorMsg(null)} className="text-rose-300 hover:text-rose-100 ml-3">
            <X className="h-3.5 w-3.5" />
          </button>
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
        <>
          {/* CONTAINERS */}
          {subTab === 'containers' && (
            <div className={`grid grid-cols-1 gap-6 ${selected ? 'xl:grid-cols-5' : ''}`}>
              <div className={selected ? 'xl:col-span-3' : ''}>
                {containers.length === 0 ? (
                  <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-8 text-center text-sm text-slate-400">
                    <Box className="h-8 w-8 mx-auto mb-2 text-slate-600" />
                    No containers found on this host.
                  </div>
                ) : viewMode === 'table' ? (
                  <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 overflow-hidden">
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
                          {containers.map((c) => {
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
                                  <div className="text-[11px] font-mono text-slate-500 truncate max-w-[260px]">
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
                                <td className="px-4 py-3 font-mono text-[11px] text-slate-400 max-w-[180px] truncate">
                                  {c.ports.length > 0 ? c.ports.join(', ') : '—'}
                                </td>
                                <td className="px-4 py-3 text-right" onClick={(e) => e.stopPropagation()}>
                                  <div className="inline-flex items-center gap-1">
                                    <button
                                      onClick={() => setSelected(c)}
                                      className="rounded-md p-1.5 text-cyan-300 hover:bg-cyan-500/15"
                                      title="View live logs"
                                    >
                                      <ScrollText className="h-3.5 w-3.5" />
                                    </button>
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
                  </div>
                ) : (
                  <div className={`grid grid-cols-1 gap-4 sm:grid-cols-2 ${selected ? '' : 'lg:grid-cols-3'}`}>
                    {containers.map((c) => {
                      const running = c.status === 'running'
                      const isSel = selected?.id === c.id
                      return (
                        <div
                          key={c.id}
                          onClick={() => setSelected(c)}
                          className={`cursor-pointer rounded-xl p-4 border flex flex-col justify-between gap-3 transition-colors ${
                            isSel
                              ? 'bg-cyan-500/10 border-cyan-500/40'
                              : 'bg-slate-900/75 border-slate-800/80 hover:border-slate-700'
                          }`}
                        >
                          <div className="space-y-1.5">
                            <div className="flex items-start justify-between gap-2">
                              <div className="font-medium text-sm text-slate-100 truncate">{c.name}</div>
                              <span
                                className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-medium shrink-0 ${
                                  running
                                    ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30'
                                    : 'bg-slate-800 text-slate-400 border border-slate-700'
                                }`}
                              >
                                <span className={`h-1.5 w-1.5 rounded-full ${running ? 'bg-emerald-400' : 'bg-slate-500'}`} />
                                {c.status}
                              </span>
                            </div>
                            <div className="text-[11px] font-mono text-slate-400 truncate">{c.image}</div>
                            <div className="text-[11px] font-mono text-slate-500 truncate">
                              {c.id} {c.ports.length > 0 ? `· ${c.ports.join(', ')}` : ''}
                            </div>
                          </div>

                          <div className="flex items-center justify-between pt-2 border-t border-slate-800/70" onClick={(e) => e.stopPropagation()}>
                            <button
                              onClick={() => setSelected(c)}
                              className="inline-flex items-center gap-1 rounded-md bg-slate-800 hover:bg-slate-700 px-2.5 py-1 text-[11px] text-cyan-300"
                            >
                              <ScrollText className="h-3 w-3" />
                              Logs
                            </button>
                            <div className="flex items-center gap-1">
                              {!running ? (
                                <button
                                  disabled={busyId === c.id}
                                  onClick={() => triggerAction(c, 'start')}
                                  className="rounded-md p-1.5 text-emerald-400 hover:bg-emerald-500/15 disabled:opacity-40"
                                  title="Start"
                                >
                                  <Play className="h-3.5 w-3.5" />
                                </button>
                              ) : (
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
                          </div>
                        </div>
                      )
                    })}
                  </div>
                )}
              </div>

              {/* Collapsible Live Logs Panel (hidden by default until a container is selected) */}
              {selected && (
                <div className="xl:col-span-2 rounded-xl bg-slate-900/75 border border-slate-800/80 flex flex-col h-[540px]">
                  <div className="flex items-center justify-between gap-2 px-4 py-3 border-b border-slate-800">
                    <div className="flex items-center gap-2 min-w-0">
                      <ScrollText className="h-4 w-4 text-cyan-400 shrink-0" />
                      <span className="text-xs font-semibold text-slate-100 truncate">
                        Logs: {selected.name}
                      </span>
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      <input
                        value={logFilter}
                        onChange={(e) => setLogFilter(e.target.value)}
                        placeholder="Filter logs..."
                        className="w-28 rounded-md bg-slate-950 border border-slate-800 px-2 py-1 text-xs text-slate-200 placeholder:text-slate-500 focus:outline-none focus:border-cyan-500"
                      />
                      <button
                        onClick={() => setSelected(null)}
                        title="Close log viewer"
                        aria-label="Close log viewer"
                        className="rounded-md p-1 text-slate-400 hover:bg-slate-800 hover:text-slate-100"
                      >
                        <X className="h-4 w-4" />
                      </button>
                    </div>
                  </div>

                  {stats && (
                    <div className="flex items-center gap-4 px-4 py-2 text-[11px] tabular-nums bg-slate-950/60 border-b border-slate-800 text-slate-300">
                      <span>CPU: <strong className="text-cyan-300">{stats.cpu_percent}%</strong></span>
                      <span>
                        MEM: <strong className="text-emerald-300">{formatBytes(stats.memory_usage_bytes)}</strong> / {formatBytes(stats.memory_limit_bytes)} ({stats.memory_percent}%)
                      </span>
                    </div>
                  )}

                  <div className="flex-1 overflow-y-auto p-3 font-mono text-[11px] leading-relaxed text-[#e5e5ea] bg-[#050507]">
                    {filteredLogs.length === 0 ? (
                      <div className="text-[#71717e]">Waiting for log output...</div>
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
              )}
            </div>
          )}

          {/* IMAGES */}
          {subTab === 'images' && (
            images.length === 0 ? (
              <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-8 text-center text-sm text-slate-400">
                <Layers className="h-8 w-8 mx-auto mb-2 text-slate-600" />
                No local Docker images found.
              </div>
            ) : viewMode === 'table' ? (
              <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 overflow-hidden">
                <div className="overflow-x-auto">
                  <table className="w-full text-xs">
                    <thead>
                      <tr className="text-left text-slate-400 bg-slate-950/60 border-b border-slate-800">
                        <th className="px-4 py-2.5 font-medium">Tag / Repository</th>
                        <th className="px-4 py-2.5 font-medium">ID</th>
                        <th className="px-4 py-2.5 font-medium">Size</th>
                        <th className="px-4 py-2.5 font-medium text-right">Actions</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800/60">
                      {images.map((img) => (
                        <tr key={img.full_id} className="hover:bg-slate-800/40">
                          <td className="px-4 py-3 font-mono text-slate-100">{img.tags.join(', ')}</td>
                          <td className="px-4 py-3 font-mono text-slate-400">{img.id}</td>
                          <td className="px-4 py-3 tabular-nums text-slate-300">{formatBytes(img.size_bytes)}</td>
                          <td className="px-4 py-3 text-right">
                            <button
                              disabled={busyId === img.id}
                              onClick={() => removeImage(img)}
                              title="Remove image"
                              className="rounded-md p-1.5 text-slate-400 hover:bg-rose-500/15 hover:text-rose-400 disabled:opacity-40"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : (
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
                {images.map((img) => (
                  <div
                    key={img.full_id}
                    className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4 flex flex-col justify-between gap-3"
                  >
                    <div className="space-y-1">
                      <div className="flex items-start justify-between gap-2">
                        <div className="font-mono text-xs font-semibold text-slate-100 break-all">
                          {img.tags[0]}
                        </div>
                        <button
                          disabled={busyId === img.id}
                          onClick={() => removeImage(img)}
                          title="Remove image"
                          className="rounded-md p-1 text-slate-400 hover:bg-rose-500/15 hover:text-rose-400 shrink-0 disabled:opacity-40"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>
                      {img.tags.length > 1 && (
                        <div className="text-[11px] font-mono text-slate-400 truncate">
                          +{img.tags.length - 1} more tags
                        </div>
                      )}
                    </div>
                    <div className="flex items-center justify-between text-[11px] font-mono text-slate-400 pt-2 border-t border-slate-800/70">
                      <span>{img.id}</span>
                      <span className="tabular-nums text-cyan-300">{formatBytes(img.size_bytes)}</span>
                    </div>
                  </div>
                ))}
              </div>
            )
          )}

          {/* VOLUMES */}
          {subTab === 'volumes' && (
            volumes.length === 0 ? (
              <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-8 text-center text-sm text-slate-400">
                <HardDrive className="h-8 w-8 mx-auto mb-2 text-slate-600" />
                No Docker volumes found.
              </div>
            ) : viewMode === 'table' ? (
              <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 overflow-hidden">
                <div className="overflow-x-auto">
                  <table className="w-full text-xs">
                    <thead>
                      <tr className="text-left text-slate-400 bg-slate-950/60 border-b border-slate-800">
                        <th className="px-4 py-2.5 font-medium">Volume</th>
                        <th className="px-4 py-2.5 font-medium">Driver</th>
                        <th className="px-4 py-2.5 font-medium">Mountpoint</th>
                        <th className="px-4 py-2.5 font-medium text-right">Actions</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800/60">
                      {volumes.map((vol) => (
                        <tr key={vol.name} className="hover:bg-slate-800/40">
                          <td className="px-4 py-3 font-mono text-slate-100 max-w-[240px] truncate">{vol.name}</td>
                          <td className="px-4 py-3 text-slate-300">{vol.driver}</td>
                          <td className="px-4 py-3 font-mono text-[11px] text-slate-500 max-w-[320px] truncate">
                            {vol.mountpoint}
                          </td>
                          <td className="px-4 py-3 text-right">
                            <button
                              disabled={busyId === vol.name}
                              onClick={() => removeVolume(vol)}
                              title="Remove volume"
                              className="rounded-md p-1.5 text-slate-400 hover:bg-rose-500/15 hover:text-rose-400 disabled:opacity-40"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : (
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
                {volumes.map((vol) => (
                  <div
                    key={vol.name}
                    className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4 flex flex-col justify-between gap-3"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="font-mono text-xs font-semibold text-slate-100 truncate" title={vol.name}>
                          {vol.name}
                        </div>
                        <div className="text-[11px] text-slate-400 mt-0.5">
                          driver: {vol.driver} · {vol.scope}
                        </div>
                      </div>
                      <button
                        disabled={busyId === vol.name}
                        onClick={() => removeVolume(vol)}
                        title="Remove volume"
                        className="rounded-md p-1 text-slate-400 hover:bg-rose-500/15 hover:text-rose-400 shrink-0 disabled:opacity-40"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </div>
                    <div className="text-[10px] font-mono text-slate-500 truncate pt-2 border-t border-slate-800/70" title={vol.mountpoint}>
                      {vol.mountpoint}
                    </div>
                  </div>
                ))}
              </div>
            )
          )}
        </>
      )}
    </div>
  )
}
