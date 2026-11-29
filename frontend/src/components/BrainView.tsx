import {
  BookOpen,
  Brain,
  CheckCircle2,
  Download,
  Edit3,
  Link2,
  Plug,
  Plus,
  RefreshCw,
  Search,
  Sparkles,
  Trash2,
  Wrench,
  X,
} from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'
import { api } from '../api/client'
import type {
  BrainMemory,
  BrainSkill,
  ContextSearchHit,
  DiscoveredSession,
  HandoffBrief,
  McpStatusResponse,
} from '../types/api'
import { MarkdownMessage } from './MarkdownMessage'

interface BrainViewProps {
  onOpenChatThread: (threadId: string) => void
  onRefreshThreads: () => Promise<void>
}

type BrainTab = 'memory' | 'skills' | 'context'
const ALL_TARGETS = ['antigravity', 'claude', 'codex', 'opencode', 'hermes'] as const

export function BrainView({ onOpenChatThread, onRefreshThreads }: BrainViewProps) {
  const [subTab, setSubTab] = useState<BrainTab>('memory')
  const [error, setError] = useState<string | null>(null)

  // Memory state
  const [memories, setMemories] = useState<BrainMemory[]>([])
  const [memQuery, setMemQuery] = useState('')
  const [memScope, setMemScope] = useState<'all' | 'global' | 'machine' | 'project'>('all')
  const [memStatus, setMemStatus] = useState<'all' | 'approved' | 'pending_review'>('all')
  const [editingMem, setEditingMem] = useState<BrainMemory | null>(null)
  const [showMemForm, setShowMemForm] = useState(false)
  const [memTitle, setMemTitle] = useState('')
  const [memContent, setMemContent] = useState('')
  const [memFormScope, setMemFormScope] = useState<'global' | 'machine' | 'project'>('global')
  const [memProject, setMemProject] = useState('personal_dashboard')
  const [memTags, setMemTags] = useState('')

  // Skills state
  const [skills, setSkills] = useState<BrainSkill[]>([])
  const [showSkillForm, setShowSkillForm] = useState(false)
  const [skillSlug, setSkillSlug] = useState('')
  const [skillName, setSkillName] = useState('')
  const [skillDesc, setSkillDesc] = useState('')
  const [skillBody, setSkillBody] = useState('')
  const [skillEnabled, setSkillEnabled] = useState(true)
  const [skillTargets, setSkillTargets] = useState<string[]>([...ALL_TARGETS])
  const [syncingSkills, setSyncingSkills] = useState(false)

  // Context & MCP state
  const [ctxQuery, setCtxQuery] = useState('')
  const [ctxHits, setCtxHits] = useState<ContextSearchHit[]>([])
  const [activeBrief, setActiveBrief] = useState<HandoffBrief | null>(null)
  const [discovered, setDiscovered] = useState<DiscoveredSession[]>([])
  const [discovering, setDiscovering] = useState(false)
  const [importingSid, setImportingSid] = useState<string | null>(null)
  const [mcpStatus, setMcpStatus] = useState<McpStatusResponse | null>(null)
  const [registeringId, setRegisteringId] = useState<string | null>(null)

  const loadMemories = useCallback(async () => {
    try {
      const res = await api.brainMemories({ q: memQuery, scope: memScope, status: memStatus })
      setMemories(res.memories)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
  }, [memQuery, memScope, memStatus])

  const loadSkills = useCallback(async () => {
    try {
      const res = await api.brainSkills()
      setSkills(res.skills)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
  }, [])

  const loadContextAndMcp = useCallback(async () => {
    try {
      const [hitsRes, mcpRes] = await Promise.all([
        api.brainSearchContext(ctxQuery),
        api.brainMcpStatus(),
      ])
      setCtxHits(hitsRes.results)
      setMcpStatus(mcpRes)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
  }, [ctxQuery])

  useEffect(() => {
    loadMemories()
  }, [loadMemories])

  useEffect(() => {
    if (subTab === 'skills') loadSkills()
    if (subTab === 'context') loadContextAndMcp()
  }, [subTab, loadSkills, loadContextAndMcp])

  // ---- Memory handlers ----
  const openNewMemory = () => {
    setEditingMem(null)
    setMemTitle('')
    setMemContent('')
    setMemFormScope('global')
    setMemProject('personal_dashboard')
    setMemTags('')
    setShowMemForm(true)
  }

  const openEditMemory = (m: BrainMemory) => {
    setEditingMem(m)
    setMemTitle(m.title)
    setMemContent(m.content)
    setMemFormScope(m.scope)
    setMemProject(m.project ?? 'personal_dashboard')
    setMemTags(m.tags.join(', '))
    setShowMemForm(true)
  }

  const saveMemory = async () => {
    if (!memTitle.trim() || !memContent.trim()) return
    setError(null)
    const tags = memTags
      .split(',')
      .map((t) => t.trim())
      .filter(Boolean)
    try {
      if (editingMem) {
        await api.updateBrainMemory(editingMem.id, {
          title: memTitle.trim(),
          content: memContent.trim(),
          scope: memFormScope,
          project: memFormScope === 'project' ? memProject.trim() : undefined,
          tags,
        })
      } else {
        await api.createBrainMemory({
          title: memTitle.trim(),
          content: memContent.trim(),
          scope: memFormScope,
          project: memFormScope === 'project' ? memProject.trim() : undefined,
          tags,
        })
      }
      setShowMemForm(false)
      await loadMemories()
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
  }

  const approveMemory = async (m: BrainMemory) => {
    await api.updateBrainMemory(m.id, { status: 'approved' })
    await loadMemories()
  }

  const deleteMemory = async (id: string) => {
    await api.deleteBrainMemory(id)
    await loadMemories()
  }

  // ---- Skills handlers ----
  const openNewSkill = () => {
    setSkillSlug('')
    setSkillName('')
    setSkillDesc('')
    setSkillBody('## Instructions\n\n1. Describe harness-agnostic workflow steps here.\n')
    setSkillEnabled(true)
    setSkillTargets([...ALL_TARGETS])
    setShowSkillForm(true)
  }

  const openEditSkill = (sk: BrainSkill) => {
    setSkillSlug(sk.slug)
    setSkillName(sk.name)
    setSkillDesc(sk.description)
    setSkillBody(sk.body)
    setSkillEnabled(sk.enabled)
    setSkillTargets(sk.targets)
    setShowSkillForm(true)
  }

  const saveSkill = async () => {
    if (!skillName.trim() || !skillBody.trim()) return
    setError(null)
    try {
      await api.upsertBrainSkill({
        slug: skillSlug.trim() || skillName.trim(),
        name: skillName.trim(),
        description: skillDesc.trim(),
        body: skillBody.trim(),
        enabled: skillEnabled,
        targets: skillTargets,
      })
      setShowSkillForm(false)
      await loadSkills()
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
  }

  const toggleSkillEnabled = async (sk: BrainSkill) => {
    await api.upsertBrainSkill({
      slug: sk.slug,
      name: sk.name,
      description: sk.description,
      body: sk.body,
      enabled: !sk.enabled,
      targets: sk.targets,
    })
    await loadSkills()
  }

  const syncSkills = async () => {
    setSyncingSkills(true)
    try {
      const res = await api.syncBrainSkills()
      setSkills(res.skills)
    } finally {
      setSyncingSkills(false)
    }
  }

  // ---- Context & MCP handlers ----
  const discoverExternal = async () => {
    setDiscovering(true)
    setError(null)
    try {
      const res = await api.brainDiscoverSessions()
      setDiscovered(res.sessions)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setDiscovering(false)
    }
  }

  const importSession = async (s: DiscoveredSession) => {
    setImportingSid(s.provider_session_id)
    setError(null)
    try {
      const res = await api.brainImportSession({
        harness_id: s.harness_id,
        provider_session_id: s.provider_session_id,
        title: s.title,
        workspace_path: s.workspace_path,
      })
      await onRefreshThreads()
      await loadContextAndMcp()
      setDiscovered((prev) =>
        prev.map((x) =>
          x.provider_session_id === s.provider_session_id ? { ...x, already_imported: true } : x,
        ),
      )
      onOpenChatThread(res.thread.id)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setImportingSid(null)
    }
  }

  const registerMcp = async (harnessId: string) => {
    setRegisteringId(harnessId)
    setError(null)
    try {
      const res = await api.brainRegisterMcp(harnessId)
      setMcpStatus(res.status)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setRegisteringId(null)
    }
  }

  const pendingCount = memories.filter((m) => m.status === 'pending_review').length

  return (
    <div className="space-y-5">
      {/* Header & Sub-tabs */}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="flex items-center gap-2 text-xl font-semibold tracking-tight text-slate-100">
            <Brain className="h-5 w-5 text-cyan-400" />
            Shared Brain
          </h1>
          <p className="text-xs text-slate-400">
            Canonical Memory Pool, Synced SKILL.md Registry, Cross-Harness Context Briefs, and Local MCP Server.
          </p>
        </div>

        <div className="inline-flex max-w-full flex-wrap items-center rounded-lg bg-slate-900 border border-slate-800 p-0.5 text-xs self-start">
          {(
            [
              { id: 'memory', label: 'Memory Pool', icon: BookOpen, badge: pendingCount > 0 ? pendingCount : null },
              { id: 'skills', label: 'Skills Registry', icon: Wrench, badge: skills.length || null },
              { id: 'context', label: 'Context & MCP', icon: Plug, badge: null },
            ] as const
          ).map((tab) => {
            const Icon = tab.icon
            const active = subTab === tab.id
            return (
              <button
                key={tab.id}
                onClick={() => setSubTab(tab.id)}
                aria-pressed={active}
                className={`inline-flex min-h-10 items-center gap-1.5 rounded-md px-2 py-1.5 font-medium transition-colors sm:min-h-0 sm:px-3 ${
                  active
                    ? 'bg-cyan-500/15 text-cyan-300 border border-cyan-500/30'
                    : 'text-slate-400 hover:text-slate-100 border border-transparent'
                }`}
              >
                <Icon className="h-3.5 w-3.5" />
                <span>{tab.label}</span>
                {tab.badge !== null && (
                  <span className="rounded-full bg-slate-800 px-1.5 text-[10px] tabular-nums text-slate-300">
                    {tab.badge}
                  </span>
                )}
              </button>
            )
          })}
        </div>
      </div>

      {error && (
        <div className="flex items-center justify-between rounded-lg bg-rose-500/10 border border-rose-500/30 px-4 py-2 text-xs text-rose-200">
          <span>{error}</span>
          <button onClick={() => setError(null)}>
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {/* ==================== 1. MEMORY POOL ==================== */}
      {subTab === 'memory' && (
        <div className="space-y-4">
          <div className="flex flex-col gap-2 md:flex-row md:items-center md:justify-between">
            <div className="flex flex-wrap items-center gap-2">
              <div className="relative">
                <Search className="h-3.5 w-3.5 text-slate-500 absolute left-2.5 top-1/2 -translate-y-1/2" />
                <input
                  value={memQuery}
                  onChange={(e) => setMemQuery(e.target.value)}
                  placeholder="FTS5 search memories..."
                  className="w-56 rounded-lg bg-slate-900 border border-slate-800 pl-8 pr-3 py-1.5 text-xs text-slate-100 placeholder:text-slate-500 focus:outline-none focus:border-cyan-500"
                />
              </div>

              <div className="inline-flex rounded-lg bg-slate-900 border border-slate-800 p-0.5 text-[11px]">
                {(['all', 'global', 'machine', 'project'] as const).map((sc) => (
                  <button
                    key={sc}
                    onClick={() => setMemScope(sc)}
                    className={`rounded-md px-2 py-1 capitalize ${
                      memScope === sc ? 'bg-slate-800 text-cyan-300 font-medium' : 'text-slate-400 hover:text-slate-200'
                    }`}
                  >
                    {sc}
                  </button>
                ))}
              </div>

              <div className="inline-flex rounded-lg bg-slate-900 border border-slate-800 p-0.5 text-[11px]">
                {(
                  [
                    { id: 'all', label: 'All' },
                    { id: 'pending_review', label: 'Pending Review' },
                    { id: 'approved', label: 'Approved' },
                  ] as const
                ).map((st) => (
                  <button
                    key={st.id}
                    onClick={() => setMemStatus(st.id)}
                    className={`rounded-md px-2 py-1 ${
                      memStatus === st.id ? 'bg-slate-800 text-cyan-300 font-medium' : 'text-slate-400 hover:text-slate-200'
                    }`}
                  >
                    {st.label}
                  </button>
                ))}
              </div>
            </div>

            <button
              onClick={openNewMemory}
              className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/15 hover:bg-cyan-500/25 border border-cyan-500/30 px-3 py-1.5 text-xs font-medium text-cyan-200 self-start"
            >
              <Plus className="h-3.5 w-3.5" />
              New Memory
            </button>
          </div>

          {showMemForm && (
            <div className="rounded-xl bg-slate-900/90 border border-cyan-500/40 p-4 space-y-3">
              <div className="flex items-center justify-between">
                <h3 className="text-xs font-semibold text-cyan-300">
                  {editingMem ? `Edit Memory (${editingMem.id})` : 'Create Shared Memory (Markdown)'}
                </h3>
                <button onClick={() => setShowMemForm(false)} className="text-slate-400 hover:text-slate-100">
                  <X className="h-4 w-4" />
                </button>
              </div>
              <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
                <input
                  value={memTitle}
                  onChange={(e) => setMemTitle(e.target.value)}
                  placeholder="Title (e.g. Tailscale Loopback Rule)"
                  className="md:col-span-2 rounded-lg bg-slate-950 border border-slate-800 px-3 py-2 text-xs text-slate-100 focus:outline-none focus:border-cyan-500"
                />
                <select
                  value={memFormScope}
                  onChange={(e) => setMemFormScope(e.target.value as 'global' | 'machine' | 'project')}
                  className="rounded-lg bg-slate-950 border border-slate-800 px-3 py-2 text-xs text-slate-100 focus:outline-none focus:border-cyan-500"
                >
                  <option value="global">Global</option>
                  <option value="machine">Machine (CachyOS)</option>
                  <option value="project">Per-Project</option>
                </select>
              </div>
              <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                {memFormScope === 'project' && (
                  <input
                    value={memProject}
                    onChange={(e) => setMemProject(e.target.value)}
                    placeholder="Project slug (e.g. personal_dashboard)"
                    className="rounded-lg bg-slate-950 border border-slate-800 px-3 py-2 text-xs font-mono text-slate-100 focus:outline-none focus:border-cyan-500"
                  />
                )}
                <input
                  value={memTags}
                  onChange={(e) => setMemTags(e.target.value)}
                  placeholder="Tags (comma-separated: git, docker, style)"
                  className="rounded-lg bg-slate-950 border border-slate-800 px-3 py-2 text-xs text-slate-100 focus:outline-none focus:border-cyan-500"
                />
              </div>
              <textarea
                rows={5}
                value={memContent}
                onChange={(e) => setMemContent(e.target.value)}
                placeholder="Write concise, harness-agnostic facts, rules, or decisions in Markdown..."
                className="w-full rounded-lg bg-slate-950 border border-slate-800 p-3 text-xs font-mono text-slate-100 focus:outline-none focus:border-cyan-500"
              />
              <div className="flex justify-end gap-2">
                <button onClick={() => setShowMemForm(false)} className="px-3 py-1.5 text-xs text-slate-400">
                  Cancel
                </button>
                <button
                  onClick={saveMemory}
                  className="rounded-lg bg-cyan-500 hover:bg-cyan-400 px-4 py-1.5 text-xs font-semibold text-slate-950"
                >
                  Save Markdown Memory
                </button>
              </div>
            </div>
          )}

          {memories.length === 0 ? (
            <div className="rounded-xl bg-slate-900/60 border border-slate-800/80 p-8 text-center text-xs text-slate-400 space-y-2">
              <BookOpen className="h-8 w-8 mx-auto text-slate-600" />
              <div>No shared memories yet. Add global preferences, machine facts, or project conventions—or let agents save them via MCP.</div>
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
              {memories.map((m) => (
                <div
                  key={m.id}
                  className={`rounded-xl border p-4 space-y-2.5 ${
                    m.status === 'pending_review'
                      ? 'bg-amber-500/5 border-amber-500/35'
                      : 'bg-slate-900/75 border-slate-800/80'
                  }`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div>
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] uppercase font-medium text-cyan-300">
                          {m.scope}
                          {m.project ? ` / ${m.project}` : ''}
                        </span>
                        {m.status === 'pending_review' && (
                          <span className="rounded bg-amber-500/20 border border-amber-500/40 px-1.5 py-0.5 text-[10px] font-medium text-amber-300">
                            Pending Review
                          </span>
                        )}
                        <span className="text-[10px] text-slate-500">by {m.author}</span>
                      </div>
                      <h3 className="text-sm font-semibold text-slate-100 mt-1">{m.title}</h3>
                    </div>

                    <div className="flex items-center gap-1 shrink-0">
                      {m.status === 'pending_review' && (
                        <button
                          onClick={() => approveMemory(m)}
                          title="Approve memory for MCP retrieval"
                          className="rounded-md bg-emerald-500/15 hover:bg-emerald-500/25 border border-emerald-500/30 px-2 py-1 text-[11px] font-medium text-emerald-300"
                        >
                          Approve
                        </button>
                      )}
                      <button
                        onClick={() => openEditMemory(m)}
                        className="rounded p-1.5 text-slate-400 hover:bg-slate-800 hover:text-slate-100"
                        title="Edit memory"
                      >
                        <Edit3 className="h-3.5 w-3.5" />
                      </button>
                      <button
                        onClick={() => deleteMemory(m.id)}
                        className="rounded p-1.5 text-slate-500 hover:bg-rose-500/15 hover:text-rose-400"
                        title="Delete memory"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  </div>

                  <div className="rounded-lg bg-slate-950/70 border border-slate-800/70 p-3">
                    <MarkdownMessage content={m.content} />
                  </div>

                  {m.tags.length > 0 && (
                    <div className="flex flex-wrap gap-1.5">
                      {m.tags.map((t) => (
                        <span key={t} className="rounded-full bg-slate-800/80 px-2 py-0.5 text-[10px] text-slate-300">
                          #{t}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* ==================== 2. SKILLS REGISTRY ==================== */}
      {subTab === 'skills' && (
        <div className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-xs text-slate-400">
              Author each <code className="text-cyan-300">SKILL.md</code> once—symlinked automatically into Antigravity, Claude, Codex, OpenCode, and Hermes.
            </p>
            <div className="flex items-center gap-2">
              <button
                disabled={syncingSkills}
                onClick={syncSkills}
                className="inline-flex items-center gap-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-3 py-1.5 text-xs font-medium text-slate-200"
              >
                <RefreshCw className={`h-3.5 w-3.5 ${syncingSkills ? 'animate-spin' : ''}`} />
                Sync All Harnesses
              </button>
              <button
                onClick={openNewSkill}
                className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/15 hover:bg-cyan-500/25 border border-cyan-500/30 px-3 py-1.5 text-xs font-medium text-cyan-200"
              >
                <Plus className="h-3.5 w-3.5" />
                New Skill
              </button>
            </div>
          </div>

          {showSkillForm && (
            <div className="rounded-xl bg-slate-900/90 border border-cyan-500/40 p-4 space-y-3">
              <div className="flex items-center justify-between">
                <h3 className="text-xs font-semibold text-cyan-300">Canonical SKILL.md Editor</h3>
                <button onClick={() => setShowSkillForm(false)} className="text-slate-400 hover:text-slate-100">
                  <X className="h-4 w-4" />
                </button>
              </div>
              <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
                <input
                  value={skillSlug}
                  onChange={(e) => setSkillSlug(e.target.value)}
                  placeholder="Slug (e.g. deploy-cachyos)"
                  className="rounded-lg bg-slate-950 border border-slate-800 px-3 py-2 text-xs font-mono text-slate-100 focus:outline-none focus:border-cyan-500"
                />
                <input
                  value={skillName}
                  onChange={(e) => setSkillName(e.target.value)}
                  placeholder="Skill Name"
                  className="md:col-span-2 rounded-lg bg-slate-950 border border-slate-800 px-3 py-2 text-xs text-slate-100 focus:outline-none focus:border-cyan-500"
                />
              </div>
              <input
                value={skillDesc}
                onChange={(e) => setSkillDesc(e.target.value)}
                placeholder="1-line description (loaded in progressive disclosure index)"
                className="w-full rounded-lg bg-slate-950 border border-slate-800 px-3 py-2 text-xs text-slate-100 focus:outline-none focus:border-cyan-500"
              />
              <div className="flex flex-wrap items-center gap-4 text-xs">
                <label className="inline-flex items-center gap-1.5 text-slate-200 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={skillEnabled}
                    onChange={(e) => setSkillEnabled(e.target.checked)}
                    className="accent-cyan-400"
                  />
                  Enabled
                </label>
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-slate-400">Sync to:</span>
                  {ALL_TARGETS.map((t) => (
                    <label key={t} className="inline-flex items-center gap-1 capitalize text-slate-300 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={skillTargets.includes(t)}
                        onChange={(e) =>
                          setSkillTargets((prev) =>
                            e.target.checked ? [...prev, t] : prev.filter((x) => x !== t),
                          )
                        }
                        className="accent-cyan-400"
                      />
                      {t}
                    </label>
                  ))}
                </div>
              </div>
              <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
                <textarea
                  rows={8}
                  value={skillBody}
                  onChange={(e) => setSkillBody(e.target.value)}
                  className="rounded-lg bg-slate-950 border border-slate-800 p-3 text-xs font-mono text-slate-100 focus:outline-none focus:border-cyan-500"
                />
                <div className="rounded-lg bg-slate-950/70 border border-slate-800 p-3 overflow-y-auto max-h-56">
                  <div className="text-[10px] uppercase tracking-wider text-slate-500 mb-1.5">Live Preview</div>
                  <MarkdownMessage content={skillBody} />
                </div>
              </div>
              <div className="flex justify-end gap-2">
                <button onClick={() => setShowSkillForm(false)} className="px-3 py-1.5 text-xs text-slate-400">
                  Cancel
                </button>
                <button
                  onClick={saveSkill}
                  className="rounded-lg bg-cyan-500 hover:bg-cyan-400 px-4 py-1.5 text-xs font-semibold text-slate-950"
                >
                  Save &amp; Sync Skill
                </button>
              </div>
            </div>
          )}

          {skills.length === 0 ? (
            <div className="rounded-xl bg-slate-900/60 border border-slate-800/80 p-8 text-center text-xs text-slate-400 space-y-2">
              <Wrench className="h-8 w-8 mx-auto text-slate-600" />
              <div>No shared skills authored yet. Click <strong>New Skill</strong> to create a canonical SKILL.md synced across all 4 harnesses.</div>
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
              {skills.map((sk) => (
                <div key={sk.slug} className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4 space-y-3">
                  <div className="flex items-start justify-between gap-2">
                    <div>
                      <div className="flex items-center gap-2">
                        <span className="font-mono text-xs font-semibold text-cyan-300">{sk.slug}</span>
                        <span
                          className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                            sk.enabled
                              ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30'
                              : 'bg-slate-800 text-slate-400'
                          }`}
                        >
                          {sk.enabled ? 'Active' : 'Disabled'}
                        </span>
                      </div>
                      <div className="text-sm font-semibold text-slate-100 mt-0.5">{sk.name}</div>
                      <p className="text-xs text-slate-400 mt-0.5">{sk.description}</p>
                    </div>
                    <div className="flex items-center gap-1 shrink-0">
                      <button
                        onClick={() => toggleSkillEnabled(sk)}
                        className="rounded-md bg-slate-800 hover:bg-slate-700 px-2 py-1 text-[11px] text-slate-200"
                      >
                        {sk.enabled ? 'Disable' : 'Enable'}
                      </button>
                      <button
                        onClick={() => openEditSkill(sk)}
                        className="rounded p-1.5 text-slate-400 hover:bg-slate-800 hover:text-slate-100"
                      >
                        <Edit3 className="h-3.5 w-3.5" />
                      </button>
                      <button
                        onClick={async () => {
                          await api.deleteBrainSkill(sk.slug)
                          await loadSkills()
                        }}
                        className="rounded p-1.5 text-slate-500 hover:bg-rose-500/15 hover:text-rose-400"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  </div>

                  {/* Per-harness symlink status */}
                  <div className="flex flex-wrap gap-1.5 pt-2 border-t border-slate-800/70">
                    {ALL_TARGETS.map((hid) => {
                      const st = sk.sync_status[hid] ?? 'disabled'
                      return (
                        <span
                          key={hid}
                          className={`inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-[10px] font-mono border ${
                            st === 'synced'
                              ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-300'
                              : st === 'conflict'
                                ? 'bg-rose-500/10 border-rose-500/30 text-rose-300'
                                : 'bg-slate-950 border-slate-800 text-slate-500'
                          }`}
                        >
                          <Link2 className="h-2.5 w-2.5" />
                          {hid}: {st}
                        </span>
                      )
                    })}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* ==================== 3. CONTEXT & MCP HUB ==================== */}
      {subTab === 'context' && (
        <div className="space-y-6">
          {/* Cross-Harness Thread Search & Handoff Briefs (full width) */}
          <div className="space-y-4">
            <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4 space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-sm font-semibold text-slate-100">Cross-Harness Thread Index &amp; Briefs</h2>
                <div className="flex items-center gap-2">
                  <div className="relative">
                    <Search className="h-3.5 w-3.5 text-slate-500 absolute left-2.5 top-1/2 -translate-y-1/2" />
                    <input
                      value={ctxQuery}
                      onChange={(e) => setCtxQuery(e.target.value)}
                      placeholder="Search across all chats..."
                      className="w-48 rounded-lg bg-slate-950 border border-slate-800 pl-8 pr-2.5 py-1.5 text-xs text-slate-100 placeholder:text-slate-500 focus:outline-none focus:border-cyan-500"
                    />
                  </div>
                  <button
                    disabled={discovering}
                    onClick={discoverExternal}
                    className="inline-flex items-center gap-1 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-2.5 py-1.5 text-xs font-medium text-slate-200"
                  >
                    <Download className="h-3.5 w-3.5 text-cyan-400" />
                    {discovering ? 'Scanning...' : 'Discover Local Sessions'}
                  </button>
                </div>
              </div>

              <div className="space-y-2 max-h-72 overflow-y-auto">
                {ctxHits.map((hit) => (
                  <div
                    key={hit.id}
                    className="flex items-start justify-between gap-3 rounded-lg bg-slate-950/70 border border-slate-800 p-3 hover:border-slate-700"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2">
                        <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] uppercase font-medium text-cyan-300">
                          {hit.harness_id}
                        </span>
                        <span className="text-xs font-semibold text-slate-100 truncate">{hit.title}</span>
                        <span className="text-[10px] text-slate-500">{hit.message_count} msgs</span>
                      </div>
                      {hit.snippet && (
                        <p className="text-[11px] text-slate-400 truncate mt-1">{hit.snippet}</p>
                      )}
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      <button
                        onClick={async () => setActiveBrief(await api.brainHandoffBrief(hit.id))}
                        className="rounded-md bg-slate-800 hover:bg-slate-700 px-2 py-1 text-[11px] text-slate-200"
                      >
                        Brief
                      </button>
                      <button
                        onClick={() => onOpenChatThread(hit.id)}
                        className="rounded-md bg-cyan-500/15 hover:bg-cyan-500/25 border border-cyan-500/30 px-2 py-1 text-[11px] text-cyan-200"
                      >
                        Open
                      </button>
                    </div>
                  </div>
                ))}
              </div>

              {activeBrief && (
                <div className="rounded-lg bg-slate-950 border border-cyan-500/40 p-3.5 space-y-2">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-cyan-300">
                      Compiled Handoff Brief — {activeBrief.title}
                    </span>
                    <button onClick={() => setActiveBrief(null)} className="text-slate-400 hover:text-slate-100">
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </div>
                  <MarkdownMessage content={activeBrief.brief_markdown} />
                </div>
              )}
            </div>

            {discovered.length > 0 && (
              <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4 space-y-2.5">
                <div className="flex items-center justify-between">
                  <h3 className="text-xs font-semibold text-slate-200">
                    Discovered Local Sessions on This PC ({discovered.length})
                  </h3>
                  <button onClick={() => setDiscovered([])} className="text-xs text-slate-500 hover:text-slate-200">
                    Clear
                  </button>
                </div>
                <div className="space-y-1.5 max-h-64 overflow-y-auto">
                  {discovered.map((s) => (
                    <div
                      key={`${s.harness_id}-${s.provider_session_id}`}
                      className="flex items-center justify-between gap-2 rounded-lg bg-slate-950/70 border border-slate-800 px-3 py-2 text-xs"
                    >
                      <div className="min-w-0">
                        <div className="flex items-center gap-1.5">
                          <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] uppercase text-cyan-300">
                            {s.harness_id}
                          </span>
                          <span className="text-slate-100 truncate">{s.title}</span>
                          <span className="text-[10px] text-slate-500">({s.message_count} msgs)</span>
                        </div>
                        <div className="text-[10px] font-mono text-slate-500">{s.provider_session_id}</div>
                      </div>
                      <button
                        disabled={s.already_imported || importingSid === s.provider_session_id}
                        onClick={() => importSession(s)}
                        className={`rounded-md px-2.5 py-1 text-[11px] font-medium shrink-0 ${
                          s.already_imported
                            ? 'bg-emerald-500/10 text-emerald-300 border border-emerald-500/30'
                            : 'bg-cyan-500/15 hover:bg-cyan-500/25 text-cyan-200 border border-cyan-500/30'
                        }`}
                      >
                        {s.already_imported
                          ? 'Imported'
                          : importingSid === s.provider_session_id
                            ? 'Importing...'
                            : 'Import'}
                      </button>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>

          {/* Local Shared-Brain MCP Server Panel (full width, below the index) */}
          <div className="rounded-xl bg-slate-900/75 border border-slate-800/80 p-4 space-y-4">
            <div className="flex items-center gap-2">
              <Sparkles className="h-4 w-4 text-cyan-400" />
              <h2 className="text-sm font-semibold text-slate-100">Local Shared-Brain MCP Server</h2>
            </div>

            <p className="text-xs text-slate-400 leading-relaxed">
              Exposes <strong>focused, prompt-cache-safe tools</strong> over stdio JSON-RPC so Antigravity, Claude, Codex, OpenCode, and Hermes can pull cross-harness context and read/write shared memory on demand.
              Agents on other tailnet machines connect under <strong>Credentials &gt; Remote access</strong>.
            </p>

            {mcpStatus && (
              <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
                <div className="space-y-1.5 lg:col-span-2">
                  <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                    Exposed Tools ({mcpStatus.tools.length})
                  </div>
                  <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                  {mcpStatus.tools.map((t) => (
                    <div key={t.name} className="rounded-lg bg-slate-950/70 border border-slate-800 px-2.5 py-1.5 text-xs">
                      <span className="font-mono text-cyan-300">{t.name}</span>
                      <div className="text-[11px] text-slate-400">{t.description}</div>
                    </div>
                  ))}
                  </div>
                </div>

                <div className="space-y-2 border-t border-slate-800/80 pt-3 lg:border-t-0 lg:border-l lg:pl-4 lg:pt-0">
                  <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                    Harness MCP Registration
                  </div>
                  {mcpStatus.harnesses.map((h) => (
                    <div
                      key={h.id}
                      className="flex items-center justify-between gap-2 rounded-lg bg-slate-950/70 border border-slate-800 px-3 py-2 text-xs"
                    >
                      <div className="min-w-0">
                        <div className="font-medium text-slate-100">{h.name}</div>
                        <div className="text-[10px] font-mono text-slate-500 truncate" title={h.config_path}>
                          {h.config_path}
                        </div>
                      </div>
                      {h.registered ? (
                        <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/15 border border-emerald-500/30 px-2 py-0.5 text-[10px] font-medium text-emerald-300 shrink-0">
                          <CheckCircle2 className="h-3 w-3" />
                          Registered
                        </span>
                      ) : (
                        <button
                          disabled={registeringId === h.id}
                          onClick={() => registerMcp(h.id)}
                          className="rounded-md bg-cyan-500/15 hover:bg-cyan-500/25 border border-cyan-500/30 px-2.5 py-1 text-[11px] font-medium text-cyan-200 shrink-0"
                        >
                          {registeringId === h.id ? 'Writing...' : 'Register'}
                        </button>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  )
}
