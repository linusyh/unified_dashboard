import {
  Code2,
  Columns2,
  ExternalLink,
  Eye,
  FilePlus2,
  GitCompare,
  History,
  MessageSquare,
  PanelLeftClose,
  PanelLeftOpen,
  Pin,
  Plus,
  RotateCcw,
  Save,
  Search,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { api, errorText } from '../api/client'
import type { ArtifactDetail, ArtifactKind, ArtifactSummary, ArtifactVersion } from '../types/api'
import { ArtifactPreview } from './ArtifactPreview'

interface ArtifactsViewProps {
  activeArtifactId: string | null
  onSelectArtifact: (id: string | null) => void
  onOpenChatThread: (threadId: string) => void
}

type ViewMode = 'preview' | 'split' | 'code' | 'diff'

interface DiffLine {
  type: 'same' | 'add' | 'del'
  text: string
  oldLine?: number
  newLine?: number
}

/** Simple client-side LCS line diff (caller handles diffs from fetched versions). */
function computeLineDiff(before: string, after: string): DiffLine[] {
  const a = before === '' ? [] : before.split('\n')
  const b = after === '' ? [] : after.split('\n')
  const m = a.length
  const n = b.length
  // Cap DP table for very large files; fall back to a compact full replacement view.
  if (m * n > 200_000) {
    return [
      ...a.map((text, idx) => ({ type: 'del' as const, text, oldLine: idx + 1 })),
      ...b.map((text, idx) => ({ type: 'add' as const, text, newLine: idx + 1 })),
    ]
  }
  const dp: number[][] = Array.from({ length: m + 1 }, () => new Array<number>(n + 1).fill(0))
  for (let i = m - 1; i >= 0; i -= 1) {
    for (let j = n - 1; j >= 0; j -= 1) {
      dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1])
    }
  }
  const out: DiffLine[] = []
  let i = 0
  let j = 0
  while (i < m && j < n) {
    if (a[i] === b[j]) {
      out.push({ type: 'same', text: a[i], oldLine: i + 1, newLine: j + 1 })
      i += 1
      j += 1
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      out.push({ type: 'del', text: a[i], oldLine: i + 1 })
      i += 1
    } else {
      out.push({ type: 'add', text: b[j], newLine: j + 1 })
      j += 1
    }
  }
  while (i < m) {
    out.push({ type: 'del', text: a[i], oldLine: i + 1 })
    i += 1
  }
  while (j < n) {
    out.push({ type: 'add', text: b[j], newLine: j + 1 })
    j += 1
  }
  return out
}

const STARTER_TEMPLATES: Array<{
  id: string
  label: string
  kind: ArtifactKind
  title: string
  description: string
  files: Record<string, string>
}> = [
  {
    id: 'interactive-calc',
    label: 'Interactive Estimator (HTML)',
    kind: 'html',
    title: 'GPU Throughput Estimator',
    description: 'Interactive single-file HTML/JS calculator with live sliders.',
    files: {
      'index.html': `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <style>
    * { box-sizing: border-box; }
    body { margin: 0; font-family: system-ui, -apple-system, sans-serif; background: #0b1020; color: #e2e8f0; padding: 24px; }
    .card { max-width: 640px; margin: 0 auto; background: #11182c; border: 1px solid #1e293b; border-radius: 14px; padding: 20px; }
    h1 { margin: 0 0 6px; font-size: 18px; color: #f8fafc; }
    p { margin: 0 0 18px; font-size: 13px; color: #94a3b8; }
    label { display: flex; justify-content: space-between; font-size: 13px; margin: 12px 0 6px; }
    input[type="range"] { width: 100%; accent-color: #22d3ee; }
    .grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-top: 20px; }
    .metric { background: #0b1224; border: 1px solid #1e293b; border-radius: 10px; padding: 12px; }
    .metric span { display: block; font-size: 11px; color: #94a3b8; text-transform: uppercase; letter-spacing: 0.05em; }
    .metric strong { display: block; margin-top: 4px; font-size: 20px; color: #22d3ee; font-variant-numeric: tabular-nums; }
  </style>
</head>
<body>
  <div class="card">
    <h1>Local LLM Token Throughput Estimator</h1>
    <p>Adjust model size and memory bandwidth to estimate decode speed.</p>
    <label><span>Model Size (GB in VRAM)</span><strong id="sizeVal">14 GB</strong></label>
    <input id="size" type="range" min="2" max="80" step="1" value="14" />
    <label><span>Memory Bandwidth (GB/s)</span><strong id="bwVal">600 GB/s</strong></label>
    <input id="bw" type="range" min="100" max="1800" step="20" value="600" />
    <label><span>Efficiency (%)</span><strong id="effVal">75%</strong></label>
    <input id="eff" type="range" min="40" max="95" step="1" value="75" />
    <div class="grid">
      <div class="metric"><span>Est. Decode</span><strong id="tps">--</strong></div>
      <div class="metric"><span>1k Tokens</span><strong id="sec1k">--</strong></div>
      <div class="metric"><span>Headroom</span><strong id="tier">--</strong></div>
    </div>
  </div>
  <script>
    const size = document.getElementById('size');
    const bw = document.getElementById('bw');
    const eff = document.getElementById('eff');
    function update() {
      const s = Number(size.value), b = Number(bw.value), e = Number(eff.value);
      document.getElementById('sizeVal').textContent = s + ' GB';
      document.getElementById('bwVal').textContent = b + ' GB/s';
      document.getElementById('effVal').textContent = e + '%';
      const tps = (b / s) * (e / 100);
      document.getElementById('tps').textContent = tps.toFixed(1) + ' tok/s';
      document.getElementById('sec1k').textContent = (1000 / tps).toFixed(1) + ' s';
      document.getElementById('tier').textContent = tps > 50 ? 'Snappy' : tps > 20 ? 'Smooth' : 'Slow';
    }
    [size, bw, eff].forEach(el => el.addEventListener('input', update));
    update();
  </script>
</body>
</html>`,
    },
  },
  {
    id: 'multi-file',
    label: 'Multi-File App (HTML + CSS + JS)',
    kind: 'html',
    title: 'Interactive Checklist',
    description: 'Multi-file artifact demonstrating local CSS & JS inlining.',
    files: {
      'index.html': `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <link rel="stylesheet" href="./styles.css" />
</head>
<body>
  <main class="wrap">
    <h1>Release Checklist</h1>
    <form id="form">
      <input id="input" placeholder="Add a check..." required />
      <button type="submit">Add</button>
    </form>
    <ul id="list"></ul>
  </main>
  <script src="./app.js"></script>
</body>
</html>`,
      'styles.css': `body { margin: 0; font-family: system-ui, sans-serif; background: #0f172a; color: #f1f5f9; padding: 24px; }
.wrap { max-width: 480px; margin: 0 auto; background: #1e293b; border-radius: 12px; padding: 20px; }
h1 { margin: 0 0 12px; font-size: 18px; }
form { display: flex; gap: 8px; margin-bottom: 14px; }
input { flex: 1; padding: 8px 10px; border-radius: 8px; border: 1px solid #334155; background: #0f172a; color: #fff; }
button { padding: 8px 14px; border-radius: 8px; border: 0; background: #22d3ee; color: #0f172a; font-weight: 600; cursor: pointer; }
ul { list-style: none; padding: 0; margin: 0; display: grid; gap: 6px; }
li { display: flex; align-items: center; gap: 8px; padding: 8px 10px; border-radius: 8px; background: #0f172a; cursor: pointer; }
li.done { opacity: 0.55; text-decoration: line-through; }`,
      'app.js': `const items = [
  { text: 'Run backend pytest', done: true },
  { text: 'Run frontend npm run build', done: false },
  { text: 'Verify sandbox isolation', done: false },
];
const list = document.getElementById('list');
function render() {
  list.innerHTML = '';
  items.forEach((item, idx) => {
    const li = document.createElement('li');
    li.className = item.done ? 'done' : '';
    li.textContent = (item.done ? '✓ ' : '○ ') + item.text;
    li.onclick = () => { item.done = !item.done; render(); };
    list.appendChild(li);
  });
}
document.getElementById('form').onsubmit = (e) => {
  e.preventDefault();
  const input = document.getElementById('input');
  items.push({ text: input.value.trim(), done: false });
  input.value = '';
  render();
};
render();`,
    },
  },
  {
    id: 'svg-diagram',
    label: 'SVG Graphic',
    kind: 'svg',
    title: 'Artifact Flow Diagram',
    description: 'Clean standalone SVG artifact.',
    files: {
      'index.svg': `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 220" width="640" height="220">
  <rect width="640" height="220" rx="16" fill="#0f172a" />
  <g font-family="system-ui, sans-serif" font-size="14" text-anchor="middle">
    <rect x="30" y="75" width="150" height="70" rx="12" fill="#1e293b" stroke="#22d3ee" stroke-width="2" />
    <text x="105" y="106" fill="#f8fafc" font-weight="600">AI Agent</text>
    <text x="105" y="126" fill="#94a3b8" font-size="12">MCP / REST</text>
    <path d="M180 110 H240" stroke="#22d3ee" stroke-width="2" />
    <rect x="245" y="75" width="150" height="70" rx="12" fill="#1e293b" stroke="#38bdf8" stroke-width="2" />
    <text x="320" y="106" fill="#f8fafc" font-weight="600">Version Store</text>
    <text x="320" y="126" fill="#94a3b8" font-size="12">SQLite + v1..vN</text>
    <path d="M395 110 H455" stroke="#38bdf8" stroke-width="2" />
    <rect x="460" y="75" width="150" height="70" rx="12" fill="#1e293b" stroke="#34d399" stroke-width="2" />
    <text x="535" y="106" fill="#f8fafc" font-weight="600">Sandboxed Iframe</text>
    <text x="535" y="126" fill="#94a3b8" font-size="12">allow-scripts only</text>
  </g>
</svg>`,
    },
  },
]

function formatRelativeTime(ts: number): string {
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - ts))
  if (diff < 60) return 'just now'
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`
  return `${Math.floor(diff / 86400)}d ago`
}

const ARTIFACTS_LIST_COLLAPSED_KEY = 'aod-artifacts-list-collapsed'

export function ArtifactsView({ activeArtifactId, onSelectArtifact, onOpenChatThread }: ArtifactsViewProps) {
  const [listCollapsed, setListCollapsed] = useState<boolean>(() => {
    try {
      return localStorage.getItem(ARTIFACTS_LIST_COLLAPSED_KEY) === 'true'
    } catch {
      return false
    }
  })
  const [items, setItems] = useState<ArtifactSummary[]>([])
  const [loadingList, setLoadingList] = useState(true)
  const [search, setSearch] = useState('')
  const [kindFilter, setKindFilter] = useState<'all' | ArtifactKind>('all')

  const [detail, setDetail] = useState<ArtifactDetail | null>(null)
  const [viewedVersion, setViewedVersion] = useState<ArtifactVersion | null>(null)
  const [loadingDetail, setLoadingDetail] = useState(false)

  const [mode, setMode] = useState<ViewMode>('preview')
  const [draftFiles, setDraftFiles] = useState<Record<string, string>>({})
  const [activeFile, setActiveFile] = useState<string>('')
  const [summaryInput, setSummaryInput] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  // New artifact modal
  const [newOpen, setNewOpen] = useState(false)
  const [newTemplateId, setNewTemplateId] = useState(STARTER_TEMPLATES[0].id)
  const [newTitle, setNewTitle] = useState(STARTER_TEMPLATES[0].title)
  const [newDesc, setNewDesc] = useState(STARTER_TEMPLATES[0].description)

  // Add file inline prompt
  const [addingFile, setAddingFile] = useState(false)
  const [newFileName, setNewFileName] = useState('')

  // Client-side diff state
  const [diffFromNum, setDiffFromNum] = useState<number>(1)
  const [diffToNum, setDiffToNum] = useState<number>(1)
  const [diffFromVer, setDiffFromVer] = useState<ArtifactVersion | null>(null)
  const [diffToVer, setDiffToVer] = useState<ArtifactVersion | null>(null)
  const [loadingDiff, setLoadingDiff] = useState(false)

  const refreshList = useCallback(async () => {
    setLoadingList(true)
    try {
      const res = await api.artifacts({ q: search.trim() || undefined, kind: kindFilter })
      setItems(res.artifacts)
      if (!activeArtifactId && res.artifacts.length > 0) {
        onSelectArtifact(res.artifacts[0].id)
      }
    } catch (err) {
      setError(errorText(err))
    } finally {
      setLoadingList(false)
    }
  }, [search, kindFilter, activeArtifactId, onSelectArtifact])

  useEffect(() => {
    try {
      localStorage.setItem(ARTIFACTS_LIST_COLLAPSED_KEY, String(listCollapsed))
    } catch {
      /* ignore */
    }
  }, [listCollapsed])

  useEffect(() => {
    void refreshList()
  }, [refreshList])

  const loadArtifact = useCallback(async (id: string) => {
    setLoadingDetail(true)
    setError(null)
    try {
      const res = await api.getArtifact(id)
      setDetail(res.artifact)
      const cur = res.artifact.current_version
      setViewedVersion(cur)
      const files = cur?.files ?? {}
      setDraftFiles(files)
      setActiveFile(cur?.entrypoint && cur.entrypoint in files ? cur.entrypoint : Object.keys(files)[0] ?? '')
      setSummaryInput('')
      const latest = res.artifact.latest_version
      setDiffToNum(latest)
      setDiffFromNum(Math.max(1, latest - 1))
    } catch (err) {
      setError(errorText(err))
      setDetail(null)
      setViewedVersion(null)
    } finally {
      setLoadingDetail(false)
    }
  }, [])

  useEffect(() => {
    if (!activeArtifactId) {
      setDetail(null)
      setViewedVersion(null)
      return
    }
    void loadArtifact(activeArtifactId)
  }, [activeArtifactId, loadArtifact])

  // Load both versions when Diff view is active
  useEffect(() => {
    if (mode !== 'diff' || !detail) return
    let cancelled = false
    setLoadingDiff(true)
    Promise.all([
      api.getArtifactVersion(detail.id, diffFromNum),
      api.getArtifactVersion(detail.id, diffToNum),
    ])
      .then(([a, b]) => {
        if (cancelled) return
        setDiffFromVer(a.version)
        setDiffToVer(b.version)
      })
      .catch((err) => {
        if (!cancelled) setError(errorText(err))
      })
      .finally(() => {
        if (!cancelled) setLoadingDiff(false)
      })
    return () => {
      cancelled = true
    }
  }, [mode, detail, diffFromNum, diffToNum])

  const handleSelectVersion = async (versionNum: number) => {
    if (!detail) return
    setError(null)
    try {
      const res = await api.getArtifactVersion(detail.id, versionNum)
      setViewedVersion(res.version)
      const files = res.version.files ?? {}
      setDraftFiles(files)
      setActiveFile(res.version.entrypoint in files ? res.version.entrypoint : Object.keys(files)[0] ?? '')
    } catch (err) {
      setError(errorText(err))
    }
  }

  const isDirty = useMemo(() => {
    const orig = viewedVersion?.files ?? {}
    const origKeys = Object.keys(orig).sort()
    const draftKeys = Object.keys(draftFiles).sort()
    if (origKeys.length !== draftKeys.length) return true
    return draftKeys.some((k, i) => k !== origKeys[i] || draftFiles[k] !== orig[k])
  }, [viewedVersion, draftFiles])

  const handleSaveNewVersion = async () => {
    if (!detail || !viewedVersion) return
    setSaving(true)
    setError(null)
    try {
      const res = await api.createArtifactVersion(detail.id, {
        files: draftFiles,
        entrypoint: viewedVersion.entrypoint in draftFiles ? viewedVersion.entrypoint : Object.keys(draftFiles)[0],
        summary: summaryInput.trim() || `Manual edit v${detail.latest_version + 1}`,
        author: 'user',
        expected_version: detail.latest_version,
        replace_all: true,
      })
      setDetail(res.artifact)
      setViewedVersion(res.version)
      setDraftFiles(res.version.files ?? {})
      setSummaryInput('')
      setDiffToNum(res.artifact.latest_version)
      setDiffFromNum(Math.max(1, res.artifact.latest_version - 1))
      await refreshList()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setSaving(false)
    }
  }

  const handleRestoreVersion = async (versionNum: number) => {
    if (!detail) return
    setSaving(true)
    setError(null)
    try {
      const res = await api.restoreArtifactVersion(detail.id, versionNum)
      setDetail(res.artifact)
      setViewedVersion(res.version)
      setDraftFiles(res.version.files ?? {})
      setDiffToNum(res.artifact.latest_version)
      setDiffFromNum(versionNum)
      await refreshList()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setSaving(false)
    }
  }

  const handleTogglePin = async () => {
    if (!detail) return
    try {
      const res = await api.updateArtifact(detail.id, { pinned: !detail.pinned })
      setDetail(res.artifact)
      await refreshList()
    } catch (err) {
      setError(errorText(err))
    }
  }

  const handleDelete = async () => {
    if (!detail) return
    if (!window.confirm(`Delete artifact "${detail.title}" and all ${detail.latest_version} version(s)?`)) return
    try {
      await api.deleteArtifact(detail.id)
      const next = items.find((i) => i.id !== detail.id)?.id ?? null
      onSelectArtifact(next)
      await refreshList()
    } catch (err) {
      setError(errorText(err))
    }
  }

  const handleCreateFromModal = async () => {
    const tpl = STARTER_TEMPLATES.find((t) => t.id === newTemplateId) ?? STARTER_TEMPLATES[0]
    setSaving(true)
    setError(null)
    try {
      const res = await api.createArtifact({
        title: newTitle.trim() || tpl.title,
        kind: tpl.kind,
        description: newDesc.trim(),
        files: tpl.files,
        summary: `Created from ${tpl.label}`,
        author: 'user',
      })
      setNewOpen(false)
      onSelectArtifact(res.artifact.id)
      await refreshList()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setSaving(false)
    }
  }

  const handleAddFile = () => {
    const clean = newFileName.trim().replace(/^\.\//, '')
    if (!clean || clean in draftFiles) return
    setDraftFiles((prev) => ({ ...prev, [clean]: '' }))
    setActiveFile(clean)
    setNewFileName('')
    setAddingFile(false)
  }

  const handleRemoveFile = (path: string) => {
    const keys = Object.keys(draftFiles)
    if (keys.length <= 1) return
    setDraftFiles((prev) => {
      const next = { ...prev }
      delete next[path]
      return next
    })
    if (activeFile === path) {
      setActiveFile(keys.find((k) => k !== path) ?? '')
    }
  }

  const viewingOlder = Boolean(detail && viewedVersion && viewedVersion.version !== detail.latest_version)
  const fullPageUrl =
    detail && viewedVersion
      ? viewingOlder
        ? api.artifactRenderUrl(detail.id, viewedVersion.version)
        : api.artifactRenderUrl(detail.id)
      : undefined
  const fullPageTitle =
    detail && viewedVersion
      ? isDirty
        ? `Open saved v${viewedVersion.version} full screen in its own webpage (save edits to include draft changes)`
        : viewingOlder
          ? `Open v${viewedVersion.version} full screen in its own webpage`
          : 'Open full screen in its own webpage (refresh tab for latest updates)'
      : 'Open full screen in its own webpage'
  const diffPaths = useMemo(() => {
    const set = new Set<string>([
      ...Object.keys(diffFromVer?.files ?? {}),
      ...Object.keys(diffToVer?.files ?? {}),
    ])
    return Array.from(set).sort()
  }, [diffFromVer, diffToVer])

  return (
    <div className="flex h-full min-h-0 flex-col gap-3 md:flex-row">
      {/* Left list panel */}
      {!listCollapsed && (
        <aside className="flex w-full shrink-0 flex-col rounded-xl border border-slate-800/80 bg-slate-900/50 md:w-72 md:h-full max-h-64 md:max-h-none overflow-hidden">
          <div className="flex items-center justify-between gap-2 border-b border-slate-800/80 px-3 py-2.5">
            <div className="flex items-center gap-2 min-w-0">
              <Sparkles className="h-4 w-4 shrink-0 text-cyan-400" />
              <h2 className="text-sm font-semibold text-slate-100 truncate">Artifacts</h2>
              <span className="rounded-full bg-slate-800 px-1.5 py-0.5 text-[10px] tabular-nums text-slate-300">
                {items.length}
              </span>
            </div>
            <div className="flex shrink-0 items-center gap-1">
              <button
                onClick={() => {
                  const tpl = STARTER_TEMPLATES[0]
                  setNewTemplateId(tpl.id)
                  setNewTitle(tpl.title)
                  setNewDesc(tpl.description)
                  setNewOpen(true)
                }}
                className="inline-flex items-center gap-1 rounded-lg bg-cyan-500/15 border border-cyan-500/30 px-2 py-1 text-xs font-medium text-cyan-300 hover:bg-cyan-500/25"
              >
                <Plus className="h-3.5 w-3.5" />
                New
              </button>
              <button
                onClick={() => setListCollapsed(true)}
                title="Collapse artifacts list"
                aria-label="Collapse artifacts list"
                aria-expanded={true}
                className="inline-flex items-center justify-center rounded-lg border border-slate-800 bg-slate-900 p-1.5 text-slate-400 hover:bg-slate-800 hover:text-slate-100 transition-colors"
              >
                <PanelLeftClose className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>

        <div className="space-y-2 border-b border-slate-800/80 p-2.5">
          <div className="relative">
            <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-500" />
            <input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search artifacts..."
              className="w-full rounded-lg border border-slate-800 bg-slate-950 pl-8 pr-2.5 py-1.5 text-xs text-slate-100 placeholder:text-slate-500 focus:border-cyan-500/60 focus:outline-none"
            />
          </div>
          <div className="flex gap-1">
            {(['all', 'html', 'svg'] as const).map((k) => (
              <button
                key={k}
                onClick={() => setKindFilter(k)}
                className={`flex-1 rounded-md px-2 py-1 text-[11px] font-medium uppercase transition-colors ${
                  kindFilter === k
                    ? 'bg-cyan-500/20 text-cyan-200 border border-cyan-500/30'
                    : 'bg-slate-950/60 text-slate-400 border border-slate-800 hover:text-slate-200'
                }`}
              >
                {k}
              </button>
            ))}
          </div>
        </div>

        <div className="flex-1 overflow-y-auto p-2 space-y-1">
          {loadingList && items.length === 0 ? (
            <div className="px-2 py-6 text-center text-xs text-slate-500">Loading artifacts...</div>
          ) : items.length === 0 ? (
            <div className="px-3 py-6 text-center text-xs text-slate-500 space-y-2">
              <p>No artifacts yet.</p>
              <p className="text-[11px] text-slate-400">
                Create one from a starter template, save an HTML/SVG block from Unified Chat, or let an agent call{' '}
                <code className="text-cyan-300">create_artifact</code> over MCP.
              </p>
            </div>
          ) : (
            items.map((item) => {
              const selected = item.id === activeArtifactId
              return (
                <button
                  key={item.id}
                  onClick={() => onSelectArtifact(item.id)}
                  className={`w-full rounded-lg border px-2.5 py-2 text-left transition-colors ${
                    selected
                      ? 'bg-cyan-500/15 border-cyan-500/35 text-slate-100'
                      : 'bg-slate-950/40 border-transparent hover:bg-slate-800/60 text-slate-300'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="min-w-0 truncate text-xs font-medium">{item.title}</span>
                    <div className="flex shrink-0 items-center gap-1">
                      {item.pinned && <Pin className="h-3 w-3 text-cyan-400" />}
                      <span className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] text-slate-300">
                        v{item.latest_version}
                      </span>
                    </div>
                  </div>
                  <div className="mt-1 flex items-center justify-between text-[10px] text-slate-500">
                    <span className="uppercase font-mono text-cyan-400/80">{item.kind}</span>
                    <span>
                      {item.author_harness} · {formatRelativeTime(item.updated_at)}
                    </span>
                  </div>
                </button>
              )
            })
          )}
        </div>
      </aside>
      )}

      {/* Main workspace */}
      <section className="flex min-h-0 flex-1 flex-col rounded-xl border border-slate-800/80 bg-slate-900/40 overflow-hidden">
        {error && (
          <div className="flex shrink-0 items-center justify-between border-b border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-200">
            <span className="min-w-0 break-words">{error}</span>
            <button onClick={() => setError(null)} className="ml-3 text-rose-300 hover:text-white">
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
        )}

        {!detail || !viewedVersion ? (
          <div className="flex flex-1 flex-col min-h-0">
            {listCollapsed && (
              <div className="flex shrink-0 items-center gap-2 border-b border-slate-800/80 bg-slate-950/70 px-3 py-2">
                <button
                  onClick={() => setListCollapsed(false)}
                  title="Show artifacts list"
                  aria-label="Show artifacts list"
                  aria-expanded={false}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-slate-800 bg-slate-900 px-2 py-1 text-xs font-medium text-slate-200 hover:bg-slate-800 transition-colors"
                >
                  <PanelLeftOpen className="h-3.5 w-3.5 text-cyan-400" />
                  Artifacts
                  <span className="rounded-full bg-slate-800 px-1.5 py-0.5 text-[10px] tabular-nums text-slate-300">
                    {items.length}
                  </span>
                </button>
              </div>
            )}
            <div className="flex flex-1 flex-col items-center justify-center p-8 text-center text-sm text-slate-400">
              {loadingDetail ? (
                <span>Loading artifact...</span>
              ) : (
                <div className="max-w-sm space-y-3">
                  <Sparkles className="mx-auto h-8 w-8 text-cyan-400/70" />
                  <div className="text-base font-semibold text-slate-200">Interactive Agent Artifacts</div>
                  <p className="text-xs text-slate-400">
                    Versioned HTML/JS and SVG pages rendered in an isolated sandbox iframe. Create one here, promote a code block from Unified Chat, or publish via MCP.
                  </p>
                  <button
                    onClick={() => setNewOpen(true)}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/20 border border-cyan-500/40 px-3 py-1.5 text-xs font-medium text-cyan-200 hover:bg-cyan-500/30"
                  >
                    <Plus className="h-3.5 w-3.5" />
                    Create Starter Artifact
                  </button>
                </div>
              )}
            </div>
          </div>
        ) : (
          <>
            {/* Artifact Header */}
            <header className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-slate-800/80 bg-slate-950/70 px-3 py-2">
              <div className="min-w-0 flex items-center gap-2">
                {listCollapsed && (
                  <button
                    onClick={() => setListCollapsed(false)}
                    title="Show artifacts list"
                    aria-label="Show artifacts list"
                    aria-expanded={false}
                    className="inline-flex shrink-0 items-center gap-1.5 rounded-lg border border-slate-800 bg-slate-900 px-2 py-1 text-xs font-medium text-slate-200 hover:bg-slate-800 transition-colors"
                  >
                    <PanelLeftOpen className="h-3.5 w-3.5 text-cyan-400" />
                    <span className="hidden sm:inline">Artifacts</span>
                    <span className="rounded-full bg-slate-800 px-1.5 py-0.5 text-[10px] tabular-nums text-slate-300">
                      {items.length}
                    </span>
                  </button>
                )}
                <span className="rounded bg-cyan-500/15 border border-cyan-500/30 px-1.5 py-0.5 font-mono text-[10px] uppercase text-cyan-300">
                  {detail.kind}
                </span>
                <h1 className="truncate text-sm font-semibold text-slate-100">{detail.title}</h1>
                <button
                  onClick={handleTogglePin}
                  title={detail.pinned ? 'Unpin artifact' : 'Pin artifact'}
                  className={`rounded p-1 transition-colors ${
                    detail.pinned ? 'text-cyan-400 bg-cyan-500/15' : 'text-slate-500 hover:bg-slate-800 hover:text-slate-200'
                  }`}
                >
                  <Pin className="h-3.5 w-3.5" />
                </button>
                {detail.thread_id && (
                  <button
                    onClick={() => onOpenChatThread(detail.thread_id!)}
                    className="inline-flex items-center gap-1 rounded-md border border-slate-800 bg-slate-900 px-2 py-0.5 text-[11px] text-slate-300 hover:bg-slate-800"
                    title="Open originating chat thread"
                  >
                    <MessageSquare className="h-3 w-3 text-cyan-400" />
                    Chat
                  </button>
                )}
              </div>

              <div className="flex flex-wrap items-center gap-2">
                {/* Version picker */}
                <div className="inline-flex items-center gap-1 rounded-lg border border-slate-800 bg-slate-900 px-2 py-1 text-xs">
                  <History className="h-3.5 w-3.5 text-slate-400" />
                  <select
                    value={viewedVersion.version}
                    onChange={(e) => void handleSelectVersion(Number(e.target.value))}
                    className="bg-transparent text-xs text-slate-200 focus:outline-none"
                    aria-label="Artifact version"
                  >
                    {detail.versions.map((v) => (
                      <option key={v.id} value={v.version} className="bg-slate-900 text-slate-100">
                        v{v.version}
                        {v.version === detail.latest_version ? ' (latest)' : ''} · {v.summary || 'Update'}
                      </option>
                    ))}
                  </select>
                </div>

                {viewingOlder && (
                  <button
                    onClick={() => void handleRestoreVersion(viewedVersion.version)}
                    disabled={saving}
                    className="inline-flex items-center gap-1 rounded-lg bg-amber-500/15 border border-amber-500/35 px-2.5 py-1 text-xs font-medium text-amber-200 hover:bg-amber-500/25 disabled:opacity-50"
                    title="Creates a new latest version copying this historical version"
                  >
                    <RotateCcw className="h-3.5 w-3.5" />
                    Restore v{viewedVersion.version}
                  </button>
                )}

                {/* View Mode Tabs */}
                <div className="inline-flex rounded-lg border border-slate-800 bg-slate-900 p-0.5 text-xs">
                  {(
                    [
                      { id: 'preview', label: 'Preview', icon: Eye },
                      { id: 'split', label: 'Split', icon: Columns2 },
                      { id: 'code', label: 'Code', icon: Code2 },
                      { id: 'diff', label: 'Diff', icon: GitCompare },
                    ] as const
                  ).map((tab) => {
                    const Icon = tab.icon
                    const active = mode === tab.id
                    return (
                      <button
                        key={tab.id}
                        onClick={() => setMode(tab.id)}
                        className={`inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium transition-colors ${
                          active ? 'bg-cyan-500/20 text-cyan-200' : 'text-slate-400 hover:text-slate-100'
                        }`}
                      >
                        <Icon className="h-3.5 w-3.5" />
                        <span className="hidden sm:inline">{tab.label}</span>
                      </button>
                    )
                  })}
                </div>

                {fullPageUrl && (
                  <a
                    href={fullPageUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/15 border border-cyan-500/35 px-2.5 py-1 text-xs font-medium text-cyan-200 hover:bg-cyan-500/25 transition-colors"
                    title={fullPageTitle}
                  >
                    <ExternalLink className="h-3.5 w-3.5" />
                    <span>Full page</span>
                  </a>
                )}

                <button
                  onClick={handleDelete}
                  className="rounded-lg border border-slate-800 bg-slate-900 p-1.5 text-slate-400 hover:border-rose-500/40 hover:bg-rose-500/10 hover:text-rose-300"
                  title="Delete artifact"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            </header>

            {/* Body */}
            <div className="flex min-h-0 flex-1 overflow-hidden">
              {(mode === 'code' || mode === 'split') && (
                <div
                  className={`flex min-h-0 flex-col border-slate-800/80 bg-[#080b12] ${
                    mode === 'split' ? 'w-1/2 border-r' : 'w-full'
                  }`}
                >
                  {/* File tabs */}
                  <div className="flex shrink-0 items-center gap-1 overflow-x-auto border-b border-slate-800/80 bg-slate-950/80 px-2 py-1.5">
                    {Object.keys(draftFiles)
                      .sort()
                      .map((path) => (
                        <div
                          key={path}
                          className={`inline-flex items-center gap-1 rounded-md border px-2 py-1 font-mono text-[11px] ${
                            activeFile === path
                              ? 'border-cyan-500/40 bg-cyan-500/15 text-cyan-200'
                              : 'border-slate-800 bg-slate-900/70 text-slate-400 hover:text-slate-200'
                          }`}
                        >
                          <button onClick={() => setActiveFile(path)}>{path}</button>
                          {Object.keys(draftFiles).length > 1 && (
                            <button
                              onClick={() => handleRemoveFile(path)}
                              className="ml-0.5 text-slate-500 hover:text-rose-300"
                              title={`Remove ${path}`}
                            >
                              <X className="h-3 w-3" />
                            </button>
                          )}
                        </div>
                      ))}
                    {addingFile ? (
                      <div className="inline-flex items-center gap-1">
                        <input
                          value={newFileName}
                          onChange={(e) => setNewFileName(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') handleAddFile()
                            if (e.key === 'Escape') setAddingFile(false)
                          }}
                          placeholder="script.js"
                          autoFocus
                          className="w-28 rounded border border-cyan-500/50 bg-slate-950 px-1.5 py-0.5 font-mono text-[11px] text-slate-100 focus:outline-none"
                        />
                        <button
                          onClick={handleAddFile}
                          className="rounded bg-cyan-500/20 px-1.5 py-0.5 text-[10px] text-cyan-200"
                        >
                          Add
                        </button>
                      </div>
                    ) : (
                      <button
                        onClick={() => setAddingFile(true)}
                        className="inline-flex items-center gap-1 rounded-md px-1.5 py-1 text-[11px] text-slate-400 hover:bg-slate-800 hover:text-slate-200"
                        title="Add file"
                      >
                        <FilePlus2 className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </div>

                  {/* Editor */}
                  <textarea
                    value={draftFiles[activeFile] ?? ''}
                    onChange={(e) =>
                      setDraftFiles((prev) => ({
                        ...prev,
                        [activeFile]: e.target.value,
                      }))
                    }
                    spellCheck={false}
                    className="min-h-0 flex-1 resize-none bg-[#06080f] p-3 font-mono text-xs leading-relaxed text-slate-100 focus:outline-none"
                  />

                  {/* Save bar */}
                  <div className="flex shrink-0 items-center gap-2 border-t border-slate-800/80 bg-slate-950/90 px-3 py-2">
                    <input
                      value={summaryInput}
                      onChange={(e) => setSummaryInput(e.target.value)}
                      placeholder={`Change note for v${detail.latest_version + 1}...`}
                      className="min-w-0 flex-1 rounded-lg border border-slate-800 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-100 placeholder:text-slate-500 focus:border-cyan-500/50 focus:outline-none"
                    />
                    <button
                      onClick={() => void handleSaveNewVersion()}
                      disabled={saving || !isDirty}
                      className="inline-flex shrink-0 items-center gap-1.5 rounded-lg bg-cyan-500 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-cyan-400 disabled:cursor-not-allowed disabled:opacity-40"
                    >
                      <Save className="h-3.5 w-3.5" />
                      Save v{detail.latest_version + 1}
                    </button>
                  </div>
                </div>
              )}

              {(mode === 'preview' || mode === 'split') && (
                <div className={mode === 'split' ? 'w-1/2 min-h-0' : 'w-full min-h-0'}>
                  <ArtifactPreview
                    kind={detail.kind}
                    entrypoint={
                      viewedVersion.entrypoint in draftFiles
                        ? viewedVersion.entrypoint
                        : Object.keys(draftFiles)[0] ?? 'index.html'
                    }
                    files={draftFiles}
                    fullPageUrl={fullPageUrl}
                    fullPageTitle={fullPageTitle}
                  />
                </div>
              )}

              {mode === 'diff' && (
                <div className="flex min-h-0 flex-1 flex-col overflow-hidden bg-[#06080f]">
                  <div className="flex shrink-0 flex-wrap items-center gap-2 border-b border-slate-800/80 bg-slate-950/80 px-3 py-2 text-xs">
                    <span className="text-slate-400">Compare:</span>
                    <select
                      value={diffFromNum}
                      onChange={(e) => setDiffFromNum(Number(e.target.value))}
                      className="rounded border border-slate-800 bg-slate-900 px-2 py-1 text-xs text-slate-200"
                    >
                      {detail.versions.map((v) => (
                        <option key={v.id} value={v.version}>
                          v{v.version} · {v.summary || 'Update'}
                        </option>
                      ))}
                    </select>
                    <span className="text-slate-500">→</span>
                    <select
                      value={diffToNum}
                      onChange={(e) => setDiffToNum(Number(e.target.value))}
                      className="rounded border border-slate-800 bg-slate-900 px-2 py-1 text-xs text-slate-200"
                    >
                      {detail.versions.map((v) => (
                        <option key={v.id} value={v.version}>
                          v{v.version} · {v.summary || 'Update'}
                        </option>
                      ))}
                    </select>
                    <span className="ml-auto text-[11px] text-slate-500">Computed client-side</span>
                  </div>

                  <div className="flex-1 overflow-y-auto p-3 space-y-4">
                    {loadingDiff ? (
                      <div className="text-xs text-slate-400">Loading versions...</div>
                    ) : diffPaths.length === 0 ? (
                      <div className="text-xs text-slate-500">No files to compare.</div>
                    ) : (
                      diffPaths.map((path) => {
                        const before = diffFromVer?.files?.[path] ?? ''
                        const after = diffToVer?.files?.[path] ?? ''
                        const lines = computeLineDiff(before, after)
                        const changed = lines.some((l) => l.type !== 'same')
                        return (
                          <div key={path} className="rounded-lg border border-slate-800 overflow-hidden">
                            <div className="flex items-center justify-between bg-slate-900/90 px-3 py-1.5 font-mono text-[11px] text-slate-200 border-b border-slate-800">
                              <span>{path}</span>
                              {!changed && <span className="text-[10px] text-slate-500">unchanged</span>}
                            </div>
                            {changed && (
                              <div className="overflow-x-auto font-mono text-[11px] leading-5">
                                {lines.map((line, idx) => (
                                  <div
                                    key={idx}
                                    className={`flex px-2 whitespace-pre ${
                                      line.type === 'add'
                                        ? 'bg-emerald-500/15 text-emerald-200'
                                        : line.type === 'del'
                                          ? 'bg-rose-500/15 text-rose-200'
                                          : 'text-slate-400'
                                    }`}
                                  >
                                    <span className="w-8 shrink-0 select-none text-right pr-2 opacity-50">
                                      {line.oldLine ?? ''}
                                    </span>
                                    <span className="w-8 shrink-0 select-none text-right pr-2 opacity-50">
                                      {line.newLine ?? ''}
                                    </span>
                                    <span className="w-4 shrink-0 select-none">
                                      {line.type === 'add' ? '+' : line.type === 'del' ? '-' : ' '}
                                    </span>
                                    <span>{line.text}</span>
                                  </div>
                                ))}
                              </div>
                            )}
                          </div>
                        )
                      })
                    )}
                  </div>
                </div>
              )}
            </div>
          </>
        )}
      </section>

      {/* New Artifact Modal */}
      {newOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-xs">
          <div className="w-full max-w-md rounded-xl border border-slate-800 bg-slate-950 p-4 shadow-2xl space-y-4">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold text-slate-100">New Interactive Artifact</h3>
              <button onClick={() => setNewOpen(false)} className="text-slate-400 hover:text-slate-100">
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="space-y-2">
              <label className="block text-xs font-medium text-slate-400">Starter Template</label>
              <div className="grid gap-1.5">
                {STARTER_TEMPLATES.map((tpl) => (
                  <button
                    key={tpl.id}
                    onClick={() => {
                      setNewTemplateId(tpl.id)
                      setNewTitle(tpl.title)
                      setNewDesc(tpl.description)
                    }}
                    className={`rounded-lg border px-3 py-2 text-left transition-colors ${
                      newTemplateId === tpl.id
                        ? 'border-cyan-500/50 bg-cyan-500/15 text-slate-100'
                        : 'border-slate-800 bg-slate-900/60 text-slate-300 hover:bg-slate-900'
                    }`}
                  >
                    <div className="text-xs font-medium">{tpl.label}</div>
                    <div className="text-[11px] text-slate-400">{tpl.description}</div>
                  </button>
                ))}
              </div>
            </div>

            <div className="space-y-1.5">
              <label className="block text-xs font-medium text-slate-400">Title</label>
              <input
                value={newTitle}
                onChange={(e) => setNewTitle(e.target.value)}
                className="w-full rounded-lg border border-slate-800 bg-slate-900 px-3 py-1.5 text-xs text-slate-100 focus:border-cyan-500/50 focus:outline-none"
              />
            </div>

            <div className="flex justify-end gap-2 pt-1">
              <button
                onClick={() => setNewOpen(false)}
                className="rounded-lg border border-slate-800 bg-slate-900 px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800"
              >
                Cancel
              </button>
              <button
                onClick={() => void handleCreateFromModal()}
                disabled={saving}
                className="rounded-lg bg-cyan-500 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-cyan-400 disabled:opacity-50"
              >
                {saving ? 'Creating...' : 'Create Artifact'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
