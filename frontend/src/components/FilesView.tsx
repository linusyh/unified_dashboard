import {
  ArrowUp,
  Check,
  ClipboardCopy,
  Copy,
  Download,
  Eye,
  EyeOff,
  File,
  FilePlus,
  Folder,
  FolderPlus,
  Link2,
  Lock,
  RefreshCw,
  SquareTerminal,
  Upload,
} from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { api, errorText } from '../api/client'
import type { FileContent, FileEntry, FileListing } from '../types/api'
import { copyText } from './CodeBlock'
import { HarnessIcon } from './HarnessIcon'
import { ThreadTerminal } from './ThreadTerminal'

// --------------------------------------------------------------------------- helpers

const HARNESSES: { id: string; label: string }[] = [
  { id: 'claude', label: 'Claude' },
  { id: 'codex', label: 'Codex' },
  { id: 'opencode', label: 'OpenCode' },
  { id: 'antigravity', label: 'AGY' },
  { id: 'hermes', label: 'Hermes' },
]
const PANES_KEY = 'aod.files.panes'
const HIDDEN_KEY = 'aod.files.hidden'
const SHELL_KEY = 'aod.files.shell'
// One shell for the Files page; it follows the active panel's folder while idle at its prompt.
const FILES_SHELL = 'shell-files'
const AGENT_KEY = 'aod.files.agent'

function load<T>(key: string, fallback: T): T {
  try {
    const raw = localStorage.getItem(key)
    return raw ? (JSON.parse(raw) as T) : fallback
  } catch {
    return fallback
  }
}

function save(key: string, value: unknown) {
  try {
    localStorage.setItem(key, JSON.stringify(value))
  } catch {
    // private mode: nothing to remember
  }
}

function fmtSize(n: number): string {
  if (n < 1024) return `${n} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let v = n / 1024
  let i = 0
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024
    i += 1
  }
  return `${v < 10 ? v.toFixed(1) : Math.round(v)} ${units[i]}`
}

function fmtTime(ts: number): string {
  if (!ts) return ''
  const d = new Date(ts * 1000)
  const sameYear = d.getFullYear() === new Date().getFullYear()
  return d.toLocaleString(undefined, {
    year: sameYear ? undefined : 'numeric',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  })
}

const isDir = (e: FileEntry) => e.type === 'dir' || e.type === 'symlink-dir'
const joinPath = (dir: string, name: string) => (dir.endsWith('/') ? `${dir}${name}` : `${dir}/${name}`)
const IMAGE_RE = /\.(png|jpe?g|gif|webp|avif|bmp|ico|svg)$/i

/** A tmux session name (letters, digits, '-', '_', max 48) for a shell opened in `dir`. */
function shellName(dir: string): string {
  const base = (dir.split('/').filter(Boolean).pop() || 'root').replace(/[^a-zA-Z0-9_-]/g, '-').slice(0, 30)
  return `sh-${base}-${Math.random().toString(36).slice(2, 6)}`
}

// --------------------------------------------------------------------------- pane state

interface PaneState {
  path: string
  listing: FileListing | null
  cursor: number
  selected: Set<string>
  loading: boolean
  error: string | null
}

const emptyPane = (path: string): PaneState => ({
  path,
  listing: null,
  cursor: 0,
  selected: new Set(),
  loading: true,
  error: null,
})

type Dialog =
  | { kind: 'confirm'; title: string; body: string; items: string[]; action: string; danger?: boolean; overwrite?: boolean; run: (overwrite: boolean) => Promise<void> }
  | { kind: 'prompt'; title: string; label: string; value: string; action: string; run: (value: string) => Promise<void> }
  | { kind: 'viewer'; entry: FileEntry; file: FileContent | null; edit: boolean; draft: string; error: string | null }

// --------------------------------------------------------------------------- component

export function FilesView({
  onOpenTerminal,
  onStartAgent,
  openRequest = null,
}: {
  onOpenTerminal: (sessionName: string) => void
  onStartAgent: (harnessId: string, dir: string) => Promise<void>
  /** Show this path (a folder, or a file's folder with the cursor on it) in the active panel. */
  openRequest?: { path: string; n: number } | null
}) {
  const initial = load<string[]>(PANES_KEY, ['~', '~'])
  const [panes, setPanes] = useState<PaneState[]>(() => [emptyPane(initial[0] || '~'), emptyPane(initial[1] || '~')])
  const [active, setActive] = useState(0)
  const [showHidden, setShowHidden] = useState(() => load<boolean>(HIDDEN_KEY, false))
  // Bottom shell panel (Ctrl+O, as in Midnight Commander). Open by default on wide screens.
  const [shellOpen, setShellOpen] = useState(() =>
    load<boolean>(SHELL_KEY, window.matchMedia('(min-width: 48rem)').matches),
  )
  const [shellReady, setShellReady] = useState(false)
  const [agent, setAgent] = useState(() => load<string>(AGENT_KEY, 'claude'))
  const [dialog, setDialog] = useState<Dialog | null>(null)
  const [editingPath, setEditingPath] = useState<number | null>(null)
  const [pathDraft, setPathDraft] = useState('')
  const [toast, setToast] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const rootRef = useRef<HTMLDivElement>(null)
  const uploadRef = useRef<HTMLInputElement>(null)
  const listRefs = [useRef<HTMLDivElement>(null), useRef<HTMLDivElement>(null)]

  const flash = (msg: string) => {
    setToast(msg)
    window.setTimeout(() => setToast((t) => (t === msg ? null : t)), 2200)
  }

  const patchPane = (i: number, patch: Partial<PaneState> | ((p: PaneState) => Partial<PaneState>)) =>
    setPanes((prev) => prev.map((p, j) => (j === i ? { ...p, ...(typeof patch === 'function' ? patch(p) : patch) } : p)))

  const navigate = useCallback(async (i: number, path: string, focusName?: string) => {
    setPanes((prev) => prev.map((p, j) => (j === i ? { ...p, loading: true, error: null } : p)))
    try {
      const listing = await api.listFiles(path)
      setPanes((prev) =>
        prev.map((p, j) => {
          if (j !== i) return p
          const visible = listing.entries.filter((e) => showHiddenRef.current || !e.name.startsWith('.'))
          const idx = focusName ? visible.findIndex((e) => e.name === focusName) + 1 : 0
          return { ...p, path: listing.path, listing, cursor: Math.max(0, idx), selected: new Set(), loading: false, error: null }
        }),
      )
    } catch (err) {
      setPanes((prev) => prev.map((p, j) => (j === i ? { ...p, loading: false, error: errorText(err) } : p)))
    }
  }, [])
  const showHiddenRef = useRef(showHidden)
  showHiddenRef.current = showHidden

  useEffect(() => {
    rootRef.current?.focus()
    // The active panel is left to an open request, if one came with the mount.
    if (!(openRequest && active === 0)) void navigate(0, panes[0].path)
    if (!(openRequest && active === 1)) void navigate(1, panes[1].path)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // Open a requested path: a folder opens; a file opens its folder with the cursor on it.
  const handledOpen = useRef(0)
  useEffect(() => {
    if (!openRequest || openRequest.n === handledOpen.current) return
    handledOpen.current = openRequest.n
    const path = openRequest.path.replace(/\/+$/, '') || '/'
    void (async () => {
      try {
        await api.listFiles(path)
        await navigate(active, path)
      } catch {
        const cut = path.lastIndexOf('/')
        const parent = cut > 0 ? path.slice(0, cut) : '/'
        const name = path.slice(cut + 1)
        if (name.startsWith('.')) setShowHidden(true)
        await navigate(active, parent, name)
      }
      rootRef.current?.focus()
    })()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openRequest])

  useEffect(() => {
    save(PANES_KEY, panes.map((p) => p.listing?.path ?? p.path))
  }, [panes])
  useEffect(() => save(HIDDEN_KEY, showHidden), [showHidden])
  useEffect(() => save(SHELL_KEY, shellOpen), [shellOpen])

  // The active panel's folder (null until listed).
  // Only a settled listing (not one being replaced) counts as the active folder.
  const activeDir = panes[active]?.loading ? null : (panes[active]?.listing?.path ?? null)
  const activeDirRef = useRef(activeDir)
  activeDirRef.current = activeDir

  // Create the shell (in the active folder) the first time the panel opens.
  useEffect(() => {
    if (!shellOpen || shellReady) return
    const dir = activeDirRef.current
    if (!dir) return
    let cancelled = false
    api
      .createTerminalSession(FILES_SHELL, undefined, dir, 'shell')
      .then(() => !cancelled && setShellReady(true))
      .catch((err) => !cancelled && flash(errorText(err)))
    return () => {
      cancelled = true
    }
  }, [shellOpen, shellReady, activeDir])

  // Follow the active folder: cd only while the shell is idle at its prompt (the backend checks).
  useEffect(() => {
    if (!shellOpen || !shellReady || !activeDir) return
    const t = window.setTimeout(() => {
      api.cdTerminalSession(FILES_SHELL, activeDir).catch(() => {})
    }, 250)
    return () => window.clearTimeout(t)
  }, [shellOpen, shellReady, activeDir])
  useEffect(() => save(AGENT_KEY, agent), [agent])

  /** Rows shown in a pane: ".." first (index 0 when there is a parent), then the entries. */
  const rowsOf = (p: PaneState): (FileEntry | null)[] => {
    const entries = (p.listing?.entries ?? []).filter((e) => showHidden || !e.name.startsWith('.'))
    return p.listing?.parent ? [null, ...entries] : entries
  }

  const pane = panes[active]
  const other = panes[1 - active]
  const rows = rowsOf(pane)
  const cursorEntry = rows[pane.cursor] ?? null

  /** What an action applies to: the selection, else the row under the cursor. */
  const targets = (): FileEntry[] => {
    const entries = pane.listing?.entries ?? []
    if (pane.selected.size) return entries.filter((e) => pane.selected.has(e.name))
    return cursorEntry ? [cursorEntry] : []
  }

  const refresh = async (both = true) => {
    await Promise.all([navigate(active, pane.path), both ? navigate(1 - active, other.path) : Promise.resolve()])
  }

  const run = async (fn: () => Promise<void>) => {
    setBusy(true)
    try {
      await fn()
    } catch (err) {
      flash(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  // ---- actions --------------------------------------------------------------------

  const open = (i: number, entry: FileEntry | null) => {
    const p = panes[i]
    if (!p.listing) return
    if (entry === null) {
      const here = p.listing.path.split('/').pop()
      if (p.listing.parent) void navigate(i, p.listing.parent, here)
      return
    }
    if (entry.blocked) {
      flash(entry.blocked)
      return
    }
    if (isDir(entry)) void navigate(i, entry.path)
    else void view(entry, false)
  }

  const view = async (entry: FileEntry, edit: boolean) => {
    if (isDir(entry)) return
    if (entry.blocked) {
      flash(entry.blocked)
      return
    }
    setDialog({ kind: 'viewer', entry, file: null, edit, draft: '', error: null })
    if (IMAGE_RE.test(entry.name)) return
    try {
      const file = await api.readFile(entry.path)
      setDialog((d) =>
        d && d.kind === 'viewer' && d.entry.path === entry.path
          ? { ...d, file, draft: file.content ?? '', edit: edit && file.writable }
          : d,
      )
    } catch (err) {
      setDialog((d) => (d && d.kind === 'viewer' ? { ...d, error: errorText(err) } : d))
    }
  }

  const copyNames = async (full: boolean) => {
    const t = targets()
    if (!t.length) return
    const text = t.map((e) => (full ? e.path : e.name)).join('\n')
    if (await copyText(text)) flash(`Copied ${t.length === 1 ? (full ? 'path' : 'name') : `${t.length} ${full ? 'paths' : 'names'}`}`)
  }

  const transfer = (move: boolean) => {
    const t = targets()
    const dest = other.listing?.path
    if (!t.length || !dest) return
    setDialog({
      kind: 'confirm',
      title: move ? 'Move' : 'Copy',
      body: `${move ? 'Move' : 'Copy'} ${t.length === 1 ? `"${t[0].name}"` : `${t.length} items`} to ${dest}`,
      items: t.map((e) => e.name),
      action: move ? 'Move' : 'Copy',
      overwrite: false,
      run: async (overwrite) => {
        const sources = t.map((e) => e.path)
        await (move ? api.moveFiles(sources, dest, overwrite) : api.copyFiles(sources, dest, overwrite))
        flash(`${move ? 'Moved' : 'Copied'} ${t.length} item${t.length === 1 ? '' : 's'}`)
        await refresh()
      },
    })
  }

  const remove = (permanent: boolean) => {
    const t = targets()
    if (!t.length) return
    setDialog({
      kind: 'confirm',
      title: permanent ? 'Delete permanently' : 'Move to Trash',
      body: permanent
        ? `Permanently delete ${t.length === 1 ? `"${t[0].name}"` : `${t.length} items`}? This can't be undone.`
        : `Move ${t.length === 1 ? `"${t[0].name}"` : `${t.length} items`} to the Trash?`,
      items: t.map((e) => e.name),
      action: permanent ? 'Delete' : 'Move to Trash',
      danger: permanent,
      run: async () => {
        await api.deleteFiles(
          t.map((e) => e.path),
          permanent,
        )
        flash(permanent ? `Deleted ${t.length}` : `Moved ${t.length} to the Trash`)
        await refresh()
      },
    })
  }

  const rename = () => {
    const e = cursorEntry
    if (!e) return
    setDialog({
      kind: 'prompt',
      title: 'Rename',
      label: `New name for "${e.name}"`,
      value: e.name,
      action: 'Rename',
      run: async (value) => {
        await api.renameFile(e.path, value)
        await navigate(active, pane.path, value)
      },
    })
  }

  const mkdir = () => {
    const dir = pane.listing?.path
    if (!dir) return
    setDialog({
      kind: 'prompt',
      title: 'New folder',
      label: `Folder name in ${dir}`,
      value: '',
      action: 'Create',
      run: async (value) => {
        await api.mkdir(joinPath(dir, value))
        await navigate(active, dir, value)
      },
    })
  }

  const newFile = () => {
    const dir = pane.listing?.path
    if (!dir) return
    setDialog({
      kind: 'prompt',
      title: 'New file',
      label: `File name in ${dir}`,
      value: '',
      action: 'Create',
      run: async (value) => {
        await api.writeFile(joinPath(dir, value), '', { create: true })
        await navigate(active, dir, value)
      },
    })
  }

  const openShell = () =>
    run(async () => {
      const dir = pane.listing?.path
      if (!dir) return
      const name = shellName(dir)
      await api.createTerminalSession(name, undefined, dir, 'shell')
      onOpenTerminal(name)
    })

  const startAgent = () =>
    run(async () => {
      const dir = pane.listing?.path
      if (dir) await onStartAgent(agent, dir)
    })

  const uploadFiles = async (files: FileList | File[]) => {
    const dir = pane.listing?.path
    if (!dir || !files.length) return
    await run(async () => {
      let n = 0
      for (const f of Array.from(files)) {
        try {
          await api.uploadFile(dir, f)
        } catch (err) {
          if ((err as { status?: number }).status === 409 && window.confirm(`"${f.name}" exists. Replace it?`)) {
            await api.uploadFile(dir, f, true)
          } else if ((err as { status?: number }).status !== 409) {
            throw err
          } else continue
        }
        n += 1
      }
      flash(`Uploaded ${n} file${n === 1 ? '' : 's'}`)
      await navigate(active, dir)
    })
  }

  // ---- keyboard ---------------------------------------------------------------------

  const moveCursor = (delta: number, extend = false) => {
    const max = rows.length - 1
    const next = Math.max(0, Math.min(max, pane.cursor + delta))
    patchPane(active, (p) => {
      const sel = new Set(p.selected)
      if (extend) {
        const e = rows[p.cursor]
        if (e) sel.has(e.name) ? sel.delete(e.name) : sel.add(e.name)
      }
      return { cursor: next, selected: sel }
    })
  }

  useEffect(() => {
    listRefs[active].current?.querySelector<HTMLElement>(`[data-row="${pane.cursor}"]`)?.scrollIntoView({ block: 'nearest' })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, pane.cursor])

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (dialog || editingPath !== null) return
    const target = e.target as HTMLElement
    if (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT') return
    const key = e.key
    const handled = () => {
      e.preventDefault()
      e.stopPropagation()
    }
    if (e.ctrlKey && !e.shiftKey && !e.altKey && key.toLowerCase() === 'o') return handled(), setShellOpen((v) => !v)
    if (key === 'ArrowDown') return handled(), moveCursor(1, e.shiftKey)
    if (key === 'ArrowUp') return handled(), moveCursor(-1, e.shiftKey)
    if (key === 'PageDown') return handled(), moveCursor(15)
    if (key === 'PageUp') return handled(), moveCursor(-15)
    if (key === 'Home') return handled(), patchPane(active, { cursor: 0 })
    if (key === 'End') return handled(), patchPane(active, { cursor: rows.length - 1 })
    if (key === 'Tab') return handled(), setActive(1 - active)
    if (key === 'Enter') return handled(), open(active, cursorEntry)
    if (key === 'Backspace') return handled(), open(active, null)
    if (key === 'Insert' || key === ' ') return handled(), moveCursor(1, true)
    if (key === 'a' && (e.ctrlKey || e.metaKey)) {
      handled()
      return patchPane(active, { selected: new Set((pane.listing?.entries ?? []).filter((x) => showHidden || !x.name.startsWith('.')).map((x) => x.name)) })
    }
    if (key === 'C' && (e.ctrlKey || e.metaKey) && e.shiftKey) return handled(), void copyNames(true)
    if (key === 'N' && (e.ctrlKey || e.metaKey) && e.shiftKey) return handled(), void copyNames(false)
    if (key === 'Escape') return handled(), patchPane(active, { selected: new Set() })
    if (key === 'F2') return handled(), rename()
    if (key === 'F3' && cursorEntry) return handled(), void view(cursorEntry, false)
    if (key === 'F4' && cursorEntry) return handled(), void view(cursorEntry, true)
    if (key === 'F5') return handled(), transfer(false)
    if (key === 'F6') return handled(), transfer(true)
    if (key === 'F7') return handled(), mkdir()
    if (key === 'F8' || key === 'Delete') return handled(), remove(e.shiftKey)
  }

  // ---- render -----------------------------------------------------------------------

  const selectedCount = pane.selected.size
  const canWrite = Boolean(pane.listing?.writable)
  const btn =
    'inline-flex items-center gap-1.5 rounded-md border border-slate-800 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-300 hover:bg-slate-800 hover:text-slate-100 disabled:cursor-not-allowed disabled:opacity-40'

  return (
    <div
      ref={rootRef}
      id="files-view"
      tabIndex={-1}
      onKeyDown={onKeyDown}
      onDragOver={(e) => e.preventDefault()}
      onDrop={(e) => {
        e.preventDefault()
        if (e.dataTransfer.files.length) void uploadFiles(e.dataTransfer.files)
      }}
      className="flex min-h-[32rem] flex-1 flex-col gap-2 outline-none"
    >
      {/* toolbar */}
      <div className="flex flex-wrap items-center gap-1.5">
        <button className={btn} onClick={() => void copyNames(false)} title="Copy name(s) (Ctrl+Shift+N)">
          <ClipboardCopy className="h-3.5 w-3.5" /> Copy name
        </button>
        <button className={btn} onClick={() => void copyNames(true)} title="Copy full path(s) (Ctrl+Shift+C)">
          <Link2 className="h-3.5 w-3.5" /> Copy path
        </button>
        <span className="mx-1 hidden h-5 w-px bg-slate-800 sm:block" />
        <button className={btn} disabled={busy || !pane.listing} onClick={() => void openShell()} title="Open a shell in this folder">
          <SquareTerminal className="h-3.5 w-3.5" /> Shell here
        </button>
        <div className="inline-flex items-center overflow-hidden rounded-md border border-slate-800 bg-slate-900">
          <select
            aria-label="Agent harness"
            value={agent}
            onChange={(e) => setAgent(e.target.value)}
            className="bg-transparent py-1.5 pl-2 pr-1 text-xs text-slate-300 focus:outline-none"
          >
            {HARNESSES.map((h) => (
              <option key={h.id} value={h.id}>
                {h.label}
              </option>
            ))}
          </select>
          <button
            className="inline-flex items-center gap-1.5 border-l border-slate-800 px-2.5 py-1.5 text-xs text-slate-300 hover:bg-slate-800 hover:text-slate-100 disabled:opacity-40"
            disabled={busy || !pane.listing}
            onClick={() => void startAgent()}
            title="Start a new agent chat with this folder as its workspace"
          >
            <HarnessIcon harness={agent} className="h-3.5 w-3.5" />
            <span>Agent here</span>
          </button>
        </div>
        <span className="mx-1 hidden h-5 w-px bg-slate-800 sm:block" />
        <button className={btn} disabled={!canWrite} onClick={mkdir} title="New folder (F7)">
          <FolderPlus className="h-3.5 w-3.5" /> Folder
        </button>
        <button className={btn} disabled={!canWrite} onClick={newFile} title="New empty file">
          <FilePlus className="h-3.5 w-3.5" /> File
        </button>
        <button className={btn} disabled={!canWrite || busy} onClick={() => uploadRef.current?.click()} title="Upload files here (or drop them on the panel)">
          <Upload className="h-3.5 w-3.5" /> Upload
        </button>
        <input
          ref={uploadRef}
          type="file"
          multiple
          className="hidden"
          onChange={(e) => {
            if (e.target.files) void uploadFiles(e.target.files)
            e.target.value = ''
          }}
        />
        {cursorEntry && !isDir(cursorEntry) && !cursorEntry.blocked && (
          <a className={btn} href={api.fileDownloadUrl(cursorEntry.path)} title="Download">
            <Download className="h-3.5 w-3.5" /> Download
          </a>
        )}
        <div className="ml-auto flex items-center gap-1.5">
          <button className={btn} onClick={() => setShowHidden((v) => !v)} aria-pressed={showHidden} title="Show hidden files">
            {showHidden ? <Eye className="h-3.5 w-3.5" /> : <EyeOff className="h-3.5 w-3.5" />}
            <span className="hidden sm:inline">Hidden</span>
          </button>
          <button
            className={btn}
            onClick={() => setShellOpen((v) => !v)}
            aria-pressed={shellOpen}
            title="Shell panel that follows the active folder (Ctrl+O)"
          >
            <SquareTerminal className="h-3.5 w-3.5" />
            <span className="hidden sm:inline">{shellOpen ? 'Hide shell' : 'Shell panel'}</span>
          </button>
          <button className={btn} onClick={() => void refresh()} title="Refresh both panels">
            <RefreshCw className={`h-3.5 w-3.5 ${busy ? 'animate-spin' : ''}`} />
          </button>
        </div>
      </div>

      {/* mobile pane switch */}
      <div className="flex gap-1 md:hidden" role="tablist" aria-label="Panel">
        {[0, 1].map((i) => (
          <button
            key={i}
            role="tab"
            aria-selected={active === i}
            onClick={() => setActive(i)}
            className={`flex-1 truncate rounded-md border px-2 py-1 text-xs ${active === i ? 'border-cyan-500/40 bg-cyan-500/10 text-cyan-100' : 'border-slate-800 text-slate-400'}`}
          >
            {i === 0 ? 'Left' : 'Right'}: {panes[i].listing?.path ?? panes[i].path}
          </button>
        ))}
      </div>

      {/* panes */}
      <div className="grid min-h-0 flex-1 grid-cols-1 gap-2 md:grid-cols-2">
        {panes.map((p, i) => {
          const prow = rowsOf(p)
          const isActive = active === i
          return (
            <section
              key={i}
              aria-label={i === 0 ? 'Left panel' : 'Right panel'}
              data-pane={i}
              onMouseDown={() => setActive(i)}
              className={`${isActive ? '' : 'hidden md:flex'} flex min-h-0 flex-col overflow-hidden rounded-xl border bg-slate-900/60 ${
                isActive ? 'border-cyan-500/40' : 'border-slate-800'
              }`}
            >
              {/* path bar */}
              <div className="flex items-center gap-1 border-b border-slate-800 px-2 py-1.5">
                <button
                  className="rounded p-1 text-slate-400 hover:bg-slate-800 hover:text-slate-100 disabled:opacity-30"
                  disabled={!p.listing?.parent}
                  onClick={() => open(i, null)}
                  title="Up (Backspace)"
                >
                  <ArrowUp className="h-3.5 w-3.5" />
                </button>
                {editingPath === i ? (
                  <form
                    className="min-w-0 flex-1"
                    onSubmit={(e) => {
                      e.preventDefault()
                      setEditingPath(null)
                      void navigate(i, pathDraft.trim() || '~')
                      rootRef.current?.focus()
                    }}
                  >
                    <input
                      autoFocus
                      name="files-path"
                      autoComplete="off"
                      data-1p-ignore="true"
                      value={pathDraft}
                      onChange={(e) => setPathDraft(e.target.value)}
                      onBlur={() => setEditingPath(null)}
                      onKeyDown={(e) => e.key === 'Escape' && setEditingPath(null)}
                      className="w-full rounded border border-cyan-500/50 bg-slate-950 px-2 py-0.5 font-mono text-base text-slate-100 focus:outline-none md:text-xs"
                    />
                  </form>
                ) : (
                  <div
                    className="flex min-w-0 flex-1 items-center overflow-x-auto font-mono text-xs text-slate-300"
                    onDoubleClick={() => {
                      setPathDraft(p.listing?.path ?? p.path)
                      setEditingPath(i)
                    }}
                    title="Double-click to type a path"
                  >
                    {(p.listing?.path ?? p.path)
                      .split('/')
                      .map((part, k, all) => {
                        const to = all.slice(0, k + 1).join('/') || '/'
                        return (
                          <span key={k} className="flex shrink-0 items-center">
                            {k > 0 && <span className="text-slate-600">/</span>}
                            <button className="rounded px-0.5 hover:bg-slate-800 hover:text-white" onClick={() => void navigate(i, to)}>
                              {part || (k === 0 ? '/' : '')}
                            </button>
                          </span>
                        )
                      })}
                  </div>
                )}
                {p.listing && !p.listing.writable && (
                  <span className="shrink-0 rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-400" title="Only your home folder can be changed">
                    read-only
                  </span>
                )}
              </div>

              {/* header */}
              <div className="grid grid-cols-[minmax(0,1fr)_5rem_8.5rem] gap-2 border-b border-slate-800/70 px-3 py-1 text-[10px] font-semibold uppercase tracking-wider text-slate-500">
                <span>Name</span>
                <span className="text-right">Size</span>
                <span className="hidden text-right sm:block">Modified</span>
              </div>

              {/* rows */}
              <div ref={listRefs[i]} role="listbox" aria-multiselectable className="min-h-0 flex-1 overflow-y-auto py-0.5 text-sm">
                {p.error && <p className="px-3 py-2 text-xs text-rose-300">{p.error}</p>}
                {p.loading && !p.listing && <p className="px-3 py-2 text-xs text-slate-500">Loading…</p>}
                {prow.map((e, k) => {
                  const atCursor = isActive && p.cursor === k
                  const sel = e !== null && p.selected.has(e.name)
                  return (
                    <div
                      key={e ? e.name : '..'}
                      data-row={k}
                      role="option"
                      aria-selected={sel}
                      onClick={(ev) => {
                        setActive(i)
                        patchPane(i, (pp) => {
                          const s = new Set(pp.selected)
                          if (e && (ev.ctrlKey || ev.metaKey)) s.has(e.name) ? s.delete(e.name) : s.add(e.name)
                          else if (e && ev.shiftKey) {
                            const [a, b] = [Math.min(pp.cursor, k), Math.max(pp.cursor, k)]
                            prow.slice(a, b + 1).forEach((x) => x && s.add(x.name))
                          } else if (!ev.shiftKey) s.clear()
                          return { cursor: k, selected: s }
                        })
                      }}
                      onDoubleClick={() => open(i, e)}
                      className={`group grid cursor-default grid-cols-[minmax(0,1fr)_5rem_8.5rem] items-center gap-2 px-3 py-[3px] ${
                        atCursor ? 'bg-cyan-500/20' : sel ? 'bg-amber-500/10' : 'hover:bg-slate-800/50'
                      }`}
                    >
                      <span className={`flex min-w-0 items-center gap-1.5 ${sel ? 'text-amber-200' : e?.blocked ? 'text-slate-500' : 'text-slate-200'}`}>
                        {e === null ? (
                          <Folder className="h-3.5 w-3.5 shrink-0 text-slate-500" />
                        ) : e.blocked ? (
                          <Lock className="h-3.5 w-3.5 shrink-0 text-slate-500" />
                        ) : isDir(e) ? (
                          <Folder className="h-3.5 w-3.5 shrink-0 text-cyan-400" />
                        ) : (
                          <File className="h-3.5 w-3.5 shrink-0 text-slate-400" />
                        )}
                        <span className={`truncate ${e && isDir(e) ? 'font-medium' : ''}`} title={e?.blocked ?? e?.target ?? undefined}>
                          {e === null ? '..' : e.name}
                          {e?.target && <span className="text-slate-500"> → {e.target}</span>}
                        </span>
                        {e && (
                          <button
                            className="ml-auto hidden shrink-0 rounded p-0.5 text-slate-500 hover:bg-slate-700 hover:text-slate-100 group-hover:inline-flex"
                            title="Copy path"
                            onClick={(ev) => {
                              ev.stopPropagation()
                              void copyText(e.path).then((ok) => ok && flash('Copied path'))
                            }}
                          >
                            <Copy className="h-3 w-3" />
                          </button>
                        )}
                      </span>
                      <span className="text-right text-xs tabular-nums text-slate-400">
                        {e === null ? '' : isDir(e) ? '' : fmtSize(e.size)}
                      </span>
                      <span className="hidden text-right text-xs tabular-nums text-slate-500 sm:block">{e ? fmtTime(e.mtime) : ''}</span>
                    </div>
                  )
                })}
              </div>

              <div className="border-t border-slate-800/70 px-3 py-1 text-[11px] text-slate-500">
                {p.listing
                  ? (() => {
                      const n = p.listing.entries.filter((x) => showHidden || !x.name.startsWith('.')).length
                      return `${n} item${n === 1 ? '' : 's'}`
                    })()
                  : ''}
                {isActive && selectedCount > 0 && <span className="text-amber-300"> · {selectedCount} selected</span>}
              </div>
            </section>
          )
        })}
      </div>

      {/* function key bar */}
      <div className="grid grid-cols-4 gap-1 sm:grid-cols-8" aria-label="File actions">
        {[
          { k: 'F2', l: 'Rename', f: rename, w: true },
          { k: 'F3', l: 'View', f: () => cursorEntry && void view(cursorEntry, false), w: false },
          { k: 'F4', l: 'Edit', f: () => cursorEntry && void view(cursorEntry, true), w: false },
          { k: 'F5', l: 'Copy →', f: () => transfer(false), w: false },
          { k: 'F6', l: 'Move →', f: () => transfer(true), w: true },
          { k: 'F7', l: 'Folder', f: mkdir, w: true },
          { k: 'F8', l: 'Delete', f: () => remove(false), w: true },
          { k: '⇧F8', l: 'Delete!', f: () => remove(true), w: true },
        ].map((b) => (
          <button
            key={b.k}
            onClick={b.f}
            disabled={b.w && !canWrite}
            className="flex items-center gap-1.5 rounded-md border border-slate-800 bg-slate-900 px-2 py-1.5 text-left text-xs text-slate-300 hover:bg-slate-800 disabled:opacity-40"
          >
            <span className="font-mono text-[10px] text-cyan-400">{b.k}</span>
            <span className="truncate">{b.l}</span>
          </button>
        ))}
      </div>

      {/* shell panel */}
      {shellOpen && (
        <section
          aria-label="Shell"
          onKeyDownCapture={(e) => {
            // Ctrl+O in the shell goes back to the panels (as in Midnight Commander).
            if (e.ctrlKey && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'o') {
              e.preventDefault()
              e.stopPropagation()
              setShellOpen(false)
              rootRef.current?.focus()
            }
          }}
          className="flex h-[38%] min-h-48 shrink-0 flex-col overflow-hidden rounded-xl border border-slate-800 bg-slate-950"
        >
          <div className="flex items-center gap-2 border-b border-slate-800 px-2.5 py-1 text-[11px] text-slate-400">
            <SquareTerminal className="h-3.5 w-3.5 shrink-0 text-cyan-400" />
            <span className="min-w-0 truncate">
              Shell · follows <span className="font-mono text-slate-300">{activeDir ?? '…'}</span> when idle
            </span>
            <button
              type="button"
              onClick={() => onOpenTerminal(FILES_SHELL)}
              className="ml-auto shrink-0 rounded px-1.5 py-0.5 hover:bg-slate-800 hover:text-slate-100"
              title="Open this shell on the Terminal page"
            >
              Open in Terminal
            </button>
            <button
              type="button"
              onClick={() => setShellOpen(false)}
              className="shrink-0 rounded px-1.5 py-0.5 hover:bg-slate-800 hover:text-slate-100"
              title="Hide the shell panel (Ctrl+O); the shell keeps running"
            >
              Hide
            </button>
          </div>
          <div className="min-h-0 flex-1">
            {shellReady ? (
              <ThreadTerminal sessionName={FILES_SHELL} autoFocus={false} />
            ) : (
              <p className="p-3 text-xs text-slate-500">Starting shell…</p>
            )}
          </div>
        </section>
      )}

      {toast && (
        <div role="status" className="fixed bottom-6 left-1/2 z-50 -translate-x-1/2 rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs text-slate-100 shadow-xl">
          {toast}
        </div>
      )}

      {dialog && (
        <FileDialog
          dialog={dialog}
          setDialog={setDialog}
          onClose={() => {
            setDialog(null)
            rootRef.current?.focus()
          }}
          onSaved={() => void navigate(active, pane.path, cursorEntry?.name)}
          flash={flash}
        />
      )}
    </div>
  )
}

// --------------------------------------------------------------------------- dialogs

function FileDialog({
  dialog,
  setDialog,
  onClose,
  onSaved,
  flash,
}: {
  dialog: Dialog
  setDialog: (d: Dialog | null | ((d: Dialog | null) => Dialog | null)) => void
  onClose: () => void
  onSaved: () => void
  flash: (msg: string) => void
}) {
  const [working, setWorking] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [value, setValue] = useState(dialog.kind === 'prompt' ? dialog.value : '')
  const [overwrite, setOverwrite] = useState(false)
  const unsaved =
    dialog.kind === 'viewer' && dialog.edit && dialog.file !== null && dialog.draft !== (dialog.file.content ?? '')
  const close = () => {
    if (unsaved && !window.confirm('Discard your unsaved changes?')) return
    onClose()
  }
  const closeRef = useRef(close)
  closeRef.current = close

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        closeRef.current()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  const go = async (fn: () => Promise<void>) => {
    setWorking(true)
    setError(null)
    try {
      await fn()
      onClose()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setWorking(false)
    }
  }

  const shell = (children: React.ReactNode, wide = false) => (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-3" onMouseDown={close}>
      <div
        role="dialog"
        aria-modal="true"
        onMouseDown={(e) => e.stopPropagation()}
        className={`flex max-h-[90dvh] w-full flex-col gap-3 rounded-xl border border-slate-700 bg-slate-900 p-4 shadow-2xl ${wide ? 'max-w-5xl' : 'max-w-md'}`}
      >
        {children}
      </div>
    </div>
  )

  if (dialog.kind === 'confirm') {
    return shell(
      <>
        <h2 className="text-sm font-semibold text-slate-100">{dialog.title}</h2>
        <p className="text-xs text-slate-300">{dialog.body}</p>
        {dialog.items.length > 1 && (
          <ul className="max-h-40 overflow-y-auto rounded border border-slate-800 bg-slate-950 px-2 py-1 font-mono text-[11px] text-slate-400">
            {dialog.items.map((n) => (
              <li key={n} className="truncate">
                {n}
              </li>
            ))}
          </ul>
        )}
        {dialog.overwrite !== undefined && (
          <label className="flex items-center gap-2 text-xs text-slate-300">
            <input type="checkbox" checked={overwrite} onChange={(e) => setOverwrite(e.target.checked)} className="accent-cyan-500" />
            Replace items that already exist there
          </label>
        )}
        {error && <p className="text-xs text-rose-300">{error}</p>}
        <div className="flex justify-end gap-2">
          <button onClick={onClose} className="rounded-md px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800">
            Cancel
          </button>
          <button
            autoFocus
            disabled={working}
            onClick={() => void go(() => dialog.run(overwrite))}
            className={`rounded-md px-3 py-1.5 text-xs font-semibold disabled:opacity-50 ${dialog.danger ? 'bg-rose-500 text-white hover:bg-rose-400' : 'bg-cyan-500 text-slate-950 hover:bg-cyan-400'}`}
          >
            {working ? 'Working…' : dialog.action}
          </button>
        </div>
      </>,
    )
  }

  if (dialog.kind === 'prompt') {
    return shell(
      <form
        className="flex flex-col gap-3"
        onSubmit={(e) => {
          e.preventDefault()
          if (value.trim()) void go(() => dialog.run(value.trim()))
        }}
      >
        <h2 className="text-sm font-semibold text-slate-100">{dialog.title}</h2>
        <label className="text-xs text-slate-400">
          {dialog.label}
          <input
            autoFocus
            name="files-name"
            autoComplete="off"
            data-1p-ignore="true"
            value={value}
            onChange={(e) => setValue(e.target.value)}
            onFocus={(e) => {
              const dot = e.target.value.lastIndexOf('.')
              e.target.setSelectionRange(0, dot > 0 ? dot : e.target.value.length)
            }}
            className="mt-1 w-full rounded-md border border-slate-700 bg-slate-950 px-2 py-1.5 font-mono text-base text-slate-100 focus:border-cyan-500 focus:outline-none md:text-sm"
          />
        </label>
        {error && <p className="text-xs text-rose-300">{error}</p>}
        <div className="flex justify-end gap-2">
          <button type="button" onClick={onClose} className="rounded-md px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800">
            Cancel
          </button>
          <button type="submit" disabled={working || !value.trim()} className="rounded-md bg-cyan-500 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-cyan-400 disabled:opacity-50">
            {dialog.action}
          </button>
        </div>
      </form>,
    )
  }

  // viewer / editor
  const { entry, file } = dialog
  const dirty = dialog.edit && file !== null && dialog.draft !== (file.content ?? '')
  const saveFile = async () => {
    if (!file) return
    setWorking(true)
    setError(null)
    try {
      const res = await api.writeFile(file.path, dialog.draft, { expectedMtime: file.mtime })
      setDialog((d) => (d && d.kind === 'viewer' && d.file ? { ...d, file: { ...d.file, content: d.draft, mtime: res.mtime } } : d))
      flash('Saved')
      onSaved()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setWorking(false)
    }
  }
  return shell(
    <>
      <div className="flex items-center gap-2">
        <h2 className="min-w-0 flex-1 truncate font-mono text-xs text-slate-200" title={entry.path}>
          {entry.path}
        </h2>
        {file?.writable && (
          <button
            onClick={() => setDialog((d) => (d && d.kind === 'viewer' ? { ...d, edit: !d.edit } : d))}
            className="rounded-md border border-slate-700 px-2 py-1 text-xs text-slate-300 hover:bg-slate-800"
          >
            {dialog.edit ? 'View' : 'Edit'}
          </button>
        )}
        {dialog.edit && (
          <button
            disabled={!dirty || working}
            onClick={() => void saveFile()}
            className="inline-flex items-center gap-1 rounded-md bg-cyan-500 px-2.5 py-1 text-xs font-semibold text-slate-950 hover:bg-cyan-400 disabled:opacity-40"
          >
            <Check className="h-3.5 w-3.5" /> Save
          </button>
        )}
        <a href={api.fileDownloadUrl(entry.path)} className="rounded-md border border-slate-700 p-1 text-slate-300 hover:bg-slate-800" title="Download">
          <Download className="h-3.5 w-3.5" />
        </a>
        <button onClick={close} className="rounded-md px-2 py-1 text-xs text-slate-400 hover:bg-slate-800">
          Close
        </button>
      </div>
      {(error || dialog.error) && <p className="text-xs text-rose-300">{error || dialog.error}</p>}
      <div className="min-h-[50dvh] flex-1 overflow-auto rounded-lg border border-slate-800 bg-slate-950">
        {IMAGE_RE.test(entry.name) ? (
          <img src={api.fileDownloadUrl(entry.path, true)} alt={entry.name} className="mx-auto max-h-[75dvh] object-contain" />
        ) : file === null ? (
          <p className="p-3 text-xs text-slate-500">{dialog.error ? '' : 'Loading…'}</p>
        ) : file.binary ? (
          <p className="p-3 text-xs text-slate-400">Binary file ({fmtSize(file.size)}). Download it to open it.</p>
        ) : dialog.edit ? (
          <textarea
            autoFocus
            spellCheck={false}
            name="files-editor"
            value={dialog.draft}
            onChange={(e) => {
              const v = e.target.value
              setDialog((d) => (d && d.kind === 'viewer' ? { ...d, draft: v } : d))
            }}
            onKeyDown={(e) => {
              if (e.key === 's' && (e.ctrlKey || e.metaKey)) {
                e.preventDefault()
                if (dirty) void saveFile()
              }
            }}
            className="h-full min-h-[60dvh] w-full resize-none bg-transparent p-3 font-mono text-xs leading-relaxed text-slate-100 focus:outline-none"
          />
        ) : (
          <pre className="whitespace-pre-wrap break-words p-3 font-mono text-xs leading-relaxed text-slate-200">
            {file.content}
            {file.truncated && '\n\n[Only the first 2 MB are shown.]'}
          </pre>
        )}
      </div>
    </>,
    true,
  )
}

export default FilesView
