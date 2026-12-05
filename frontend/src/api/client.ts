import type {
  ArtifactDetail,
  ArtifactKind,
  ArtifactSummary,
  ArtifactVersion,
  CleanupInventory,
  CleanupResult,
  FileContent,
  FileEntry,
  FileListing,
  McpToken,
  McpTokenScope,
} from '../types/api'
import type {
  AgentMessage,
  BrainMemory,
  BrainSkill,
  ChatEngine,
  ChatEnginesResponse,
  ChatModelsResponse,
  ChatThread,
  CommentReply,
  CommentSetDetail,
  CommentSetsResponse,
  ContextSearchHit,
  DiscoveredSession,
  DockerImagesResponse,
  DockerListResponse,
  DockerStats,
  DockerVolumesResponse,
  HandoffBrief,
  HarnessStatus,
  HealthInfo,
  McpStatusResponse,
  NativeSessionsResponse,
  NavTab,
  SystemSnapshot,
  TailscaleStatus,
  TmuxSession,
  UiComment,
  SpeechSegments,
  SpokenClip,
  TtsOpts,
  TtsStatus,
  VoiceClip,
  VoiceContext,
  VoiceStatus,
} from '../types/api'

async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
    ...init,
  })
  if (!resp.ok) {
    const text = await resp.text()
    throw new Error(text || `HTTP ${resp.status}`)
  }
  return resp.json() as Promise<T>
}

/** Human-readable text for a failed request: FastAPI's `{"detail": ...}` body when present. */
export function errorText(err: unknown): string {
  const raw = err instanceof Error ? err.message : String(err)
  try {
    const parsed = JSON.parse(raw)
    if (parsed && typeof parsed.detail === 'string') return parsed.detail
    if (parsed && Array.isArray(parsed.detail)) {
      return parsed.detail.map((d: { msg?: string }) => d?.msg ?? JSON.stringify(d)).join('; ')
    }
  } catch {
    // not JSON: fall through to the raw text
  }
  return raw
}

export function wsUrl(path: string): string {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${proto}//${window.location.host}${path}`
}

export const api = {
  health: () => fetchJson<HealthInfo>('/api/health'),
  // ---- Voice ----
  ttsStatus: () => fetchJson<TtsStatus>('/api/voice/tts/status'),
  startTts: () => fetchJson<TtsStatus>('/api/voice/tts/start', { method: 'POST' }),
  saveTtsSettings: (engine: string, voice: string, opts?: TtsOpts) =>
    fetchJson<{ engine: string; voice: string; opts: Record<string, TtsOpts>; restarted: boolean }>(
      '/api/voice/tts/settings',
      { method: 'PUT', body: JSON.stringify({ engine, voice, opts: opts ?? null }) },
    ),
  planSpeech: (text: string) =>
    fetchJson<SpeechSegments>('/api/voice/tts/plan', { method: 'POST', body: JSON.stringify({ text }) }),
  /**
   * Synthesise one chunk. `opts` left out means "use the saved tuning", which is what read-aloud
   * wants; the tuning lab passes a dict so a trial never depends on what happens to be saved.
   */
  speak: async (
    text: string,
    voice?: string,
    opts?: TtsOpts,
    signal?: AbortSignal,
  ): Promise<SpokenClip> => {
    const resp = await fetch('/api/voice/tts/speak', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, voice, opts: opts ?? null }),
      signal,
    })
    if (!resp.ok) throw new Error(await resp.text())
    const num = (name: string) => Number(resp.headers.get(name) ?? '0') || 0
    return {
      blob: await resp.blob(),
      synthSeconds: num('X-Synth-Seconds'),
      audioSeconds: num('X-Audio-Seconds'),
      rtf: num('X-Rtf'),
    }
  },
  voiceStatus: () => fetchJson<VoiceStatus>('/api/voice/status'),
  startVoice: () => fetchJson<VoiceStatus>('/api/voice/start', { method: 'POST' }),
  voiceContext: (threadId: string | null) =>
    fetchJson<VoiceContext>(`/api/voice/context${threadId ? `?thread_id=${encodeURIComponent(threadId)}` : ''}`),
  voiceGlossary: () => fetchJson<{ terms: string[] }>('/api/voice/glossary'),
  saveVoiceGlossary: (terms: string[]) =>
    fetchJson<{ terms: string[] }>('/api/voice/glossary', { method: 'PUT', body: JSON.stringify({ terms }) }),
  voiceClips: () => fetchJson<{ clips: VoiceClip[] }>('/api/voice/clips'),
  saveVoiceClip: (clip: Pick<VoiceClip, 'context' | 'terms' | 'summary' | 'partial' | 'final' | 'reference'> & { pcm_b64: string }) =>
    fetchJson<{ clip: VoiceClip }>('/api/voice/clips', { method: 'POST', body: JSON.stringify(clip) }),
  compareVoiceClip: (id: string) =>
    fetchJson<{ clip: VoiceClip }>(`/api/voice/clips/${id}/compare`, { method: 'POST' }),
  deleteVoiceClip: (id: string) => fetchJson<{ deleted: string }>(`/api/voice/clips/${id}`, { method: 'DELETE' }),
  // ---- File manager ----
  listFiles: (path: string) => fetchJson<FileListing>(`/api/files/list?path=${encodeURIComponent(path)}`),
  readFile: (path: string) => fetchJson<FileContent>(`/api/files/read?path=${encodeURIComponent(path)}`),
  fileDownloadUrl: (path: string, inline = false) =>
    `/api/files/download?path=${encodeURIComponent(path)}${inline ? '&inline=true' : ''}`,
  mkdir: (path: string) =>
    fetchJson<{ entry: FileEntry }>('/api/files/mkdir', { method: 'POST', body: JSON.stringify({ path }) }),
  renameFile: (path: string, newName: string) =>
    fetchJson<{ entry: FileEntry }>('/api/files/rename', {
      method: 'POST',
      body: JSON.stringify({ path, new_name: newName }),
    }),
  copyFiles: (sources: string[], destDir: string, overwrite = false) =>
    fetchJson<{ done: string[] }>('/api/files/copy', {
      method: 'POST',
      body: JSON.stringify({ sources, dest_dir: destDir, overwrite }),
    }),
  moveFiles: (sources: string[], destDir: string, overwrite = false) =>
    fetchJson<{ done: string[] }>('/api/files/move', {
      method: 'POST',
      body: JSON.stringify({ sources, dest_dir: destDir, overwrite }),
    }),
  deleteFiles: (paths: string[], permanent = false) =>
    fetchJson<{ deleted: string[] }>('/api/files/delete', {
      method: 'POST',
      body: JSON.stringify({ paths, permanent }),
    }),
  writeFile: (path: string, content: string, opts: { expectedMtime?: number; create?: boolean } = {}) =>
    fetchJson<{ entry: FileEntry; mtime: number }>('/api/files/write', {
      method: 'PUT',
      body: JSON.stringify({ path, content, expected_mtime: opts.expectedMtime ?? null, create: Boolean(opts.create) }),
    }),
  uploadChatImage: async (image: Blob) => {
    const resp = await fetch('/api/chat/images', { method: 'POST', body: image })
    if (!resp.ok) throw new Error((await resp.text()) || `HTTP ${resp.status}`)
    return (await resp.json()) as { path: string; size: number }
  },
  uploadFile: async (dir: string, file: File, overwrite = false) => {
    const qs = new URLSearchParams({ dir, name: file.name, overwrite: String(overwrite) })
    const resp = await fetch(`/api/files/upload?${qs}`, { method: 'PUT', body: file })
    if (!resp.ok) {
      const err = new Error((await resp.text()) || `HTTP ${resp.status}`) as Error & { status?: number }
      err.status = resp.status
      throw err
    }
    return (await resp.json()) as { entry: FileEntry }
  },
  mcpTokens: () => fetchJson<{ tokens: McpToken[] }>('/api/mcp/tokens'),
  createMcpToken: (name: string, scope: McpTokenScope) =>
    fetchJson<{ token: string; record: McpToken }>('/api/mcp/tokens', {
      method: 'POST',
      body: JSON.stringify({ name, scope }),
    }),
  revokeMcpToken: (id: string) =>
    fetchJson<{ ok: boolean }>(`/api/mcp/tokens/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  systemSnapshot: () => fetchJson<SystemSnapshot>('/api/system/snapshot'),
  tailscaleStatus: () => fetchJson<TailscaleStatus>('/api/system/tailscale'),

  dockerContainers: () => fetchJson<DockerListResponse>('/api/docker/containers'),
  dockerStats: (id: string) => fetchJson<DockerStats>(`/api/docker/containers/${encodeURIComponent(id)}/stats`),
  dockerAction: (id: string, action: 'start' | 'stop' | 'restart') =>
    fetchJson<{ ok: boolean; status: string }>(
      `/api/docker/containers/${encodeURIComponent(id)}/${action}`,
      { method: 'POST' },
    ),
  dockerImages: () => fetchJson<DockerImagesResponse>('/api/docker/images'),
  deleteDockerImage: (id: string, force = false) =>
    fetchJson<{ ok: boolean }>(
      `/api/docker/images/${encodeURIComponent(id)}?force=${force ? 'true' : 'false'}`,
      { method: 'DELETE' },
    ),
  dockerVolumes: () => fetchJson<DockerVolumesResponse>('/api/docker/volumes'),
  deleteDockerVolume: (name: string, force = false) =>
    fetchJson<{ ok: boolean }>(
      `/api/docker/volumes/${encodeURIComponent(name)}?force=${force ? 'true' : 'false'}`,
      { method: 'DELETE' },
    ),

  harnesses: () => fetchJson<{ harnesses: HarnessStatus[] }>('/api/harnesses'),
  launchHarnessTerminal: (
    harnessId: string,
    mode: 'cli' | 'login' = 'cli',
    sessionName?: string,
  ) =>
    fetchJson<{ session: TmuxSession; command: string }>(
      `/api/harnesses/${encodeURIComponent(harnessId)}/terminal`,
      {
        method: 'POST',
        body: JSON.stringify({ mode, session_name: sessionName }),
      },
    ),

  terminalSessions: () => fetchJson<{ sessions: TmuxSession[] }>('/api/terminal/sessions'),
  createTerminalSession: (name: string, command?: string, cwd?: string, harness?: string) =>
    fetchJson<{ session: TmuxSession }>('/api/terminal/sessions', {
      method: 'POST',
      body: JSON.stringify({ name, command, cwd, harness }),
    }),
  renameTerminalSession: (oldName: string, newName: string) =>
    fetchJson<{ ok: boolean; old_name: string; new_name: string; session: TmuxSession }>(
      `/api/terminal/sessions/${encodeURIComponent(oldName)}`,
      {
        method: 'PATCH',
        body: JSON.stringify({ new_name: newName }),
      },
    ),
  cdTerminalSession: (name: string, path: string) =>
    fetchJson<{ ok: boolean; changed: boolean; path: string }>(`/api/terminal/sessions/${encodeURIComponent(name)}/cd`, {
      method: 'POST',
      body: JSON.stringify({ path }),
    }),
  cleanupInventory: () => fetchJson<CleanupInventory>('/api/terminal/cleanup'),
  endSessions: (names: string[], includeProtected: string[]) =>
    fetchJson<CleanupResult>('/api/terminal/cleanup/end', {
      method: 'POST',
      body: JSON.stringify({ names, include_protected: includeProtected }),
    }),
  killTerminalSession: (name: string) =>
    fetchJson<{ ok: boolean }>(`/api/terminal/sessions/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    }),
  captureTerminalPane: (name: string, lines = 1000, joinWrapped = true) =>
    fetchJson<{ session: string; lines: number; joined_wrapped: boolean; text: string; line_count: number }>(
      `/api/terminal/sessions/${encodeURIComponent(name)}/capture?lines=${lines}&join_wrapped=${joinWrapped ? 'true' : 'false'}`,
    ),

  chatModels: (refresh = false) =>
    fetchJson<ChatModelsResponse>(refresh ? '/api/chat/models?refresh=true' : '/api/chat/models'),
  chatThreads: (harnessId?: string, includeArchived = true) => {
    const usp = new URLSearchParams()
    if (harnessId) usp.set('harness_id', harnessId)
    usp.set('include_archived', includeArchived ? 'true' : 'false')
    return fetchJson<{ threads: ChatThread[] }>(`/api/chat/threads?${usp.toString()}`)
  },
  createChatThread: (payload: {
    harness_id: string
    title?: string
    workspace_path?: string
    model?: string
    effort?: string
    permission_mode?: string
    engine?: ChatEngine
  }) =>
    fetchJson<{ thread: ChatThread }>('/api/chat/threads', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateChatThread: (
    threadId: string,
    payload: {
      title?: string
      model?: string | null
      effort?: string | null
      permission_mode?: string
      archived?: boolean
      engine?: ChatEngine
      accept_agent_messages?: boolean
      can_spawn_agents?: boolean
    },
  ) =>
    fetchJson<{ thread: ChatThread }>(`/api/chat/threads/${encodeURIComponent(threadId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  agentMessages: (threadId: string, limit = 30) =>
    fetchJson<{ messages: AgentMessage[] }>(
      `/api/agents/messages?thread_id=${encodeURIComponent(threadId)}&limit=${limit}`,
    ),
  getChatThread: (threadId: string, signal?: AbortSignal) =>
    fetchJson<{ thread: ChatThread }>(`/api/chat/threads/${encodeURIComponent(threadId)}`, { signal }),
  syncChatThread: (threadId: string) =>
    fetchJson<{ thread: ChatThread }>(`/api/chat/threads/${encodeURIComponent(threadId)}/sync`, {
      method: 'POST',
    }),
  forkChatThread: (
    threadId: string,
    payload: { message_id?: string; harness_id?: string; title?: string } = {},
  ) =>
    fetchJson<{ thread: ChatThread }>(`/api/chat/threads/${encodeURIComponent(threadId)}/fork`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  deleteChatThread: (threadId: string) =>
    fetchJson<{ ok: boolean }>(`/api/chat/threads/${encodeURIComponent(threadId)}`, {
      method: 'DELETE',
    }),
  cancelChatTurn: (threadId: string) =>
    fetchJson<{ ok: boolean; cancelled: boolean }>(
      `/api/chat/threads/${encodeURIComponent(threadId)}/cancel`,
      { method: 'POST' },
    ),
  dropThreadToTerminal: (threadId: string) =>
    fetchJson<{ session: TmuxSession; command: string; shared_terminal?: boolean }>(
      `/api/chat/threads/${encodeURIComponent(threadId)}/terminal`,
      { method: 'POST' },
    ),
  chatEngines: () => fetchJson<ChatEnginesResponse>('/api/chat/engines'),
  nativeSessions: (params: { harness_id?: string; workspace?: string; limit?: number } = {}) => {
    const usp = new URLSearchParams()
    if (params.harness_id) usp.set('harness_id', params.harness_id)
    if (params.workspace) usp.set('workspace', params.workspace)
    if (params.limit) usp.set('limit', String(params.limit))
    const qs = usp.toString()
    return fetchJson<NativeSessionsResponse>(qs ? `/api/chat/native-sessions?${qs}` : '/api/chat/native-sessions')
  },
  adoptNativeSession: (payload: {
    harness_id: string
    provider_session_id: string
    workspace_path?: string
    title?: string
  }) =>
    fetchJson<{ thread: ChatThread; adopted: boolean }>('/api/chat/threads/adopt', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  commentSets: () => fetchJson<CommentSetsResponse>('/api/comments/sets'),
  activeCommentSet: () => fetchJson<CommentSetDetail>('/api/comments/active'),
  getCommentSet: (setName: string) =>
    fetchJson<CommentSetDetail>(`/api/comments/sets/${encodeURIComponent(setName)}`),
  createCommentSet: (name: string, description = '', activate = true) =>
    fetchJson<{ set: CommentSetDetail }>('/api/comments/sets', {
      method: 'POST',
      body: JSON.stringify({ name, description, activate }),
    }),
  activateCommentSet: (setName: string) =>
    fetchJson<{ active_set: string; set: CommentSetDetail }>(
      `/api/comments/sets/${encodeURIComponent(setName)}/activate`,
      { method: 'POST' },
    ),
  deleteCommentSet: (setName: string) =>
    fetchJson<{ ok: boolean; deleted: string; active_set: string }>(
      `/api/comments/sets/${encodeURIComponent(setName)}`,
      { method: 'DELETE' },
    ),
  addUiComment: (
    setName: string,
    payload: {
      tab: NavTab
      selector: string
      element_tag: string
      element_label: string
      element_text: string
      rect: { x: number; y: number; width: number; height: number }
      body: string
      author?: string
    },
  ) =>
    fetchJson<{ comment: UiComment }>(
      `/api/comments/sets/${encodeURIComponent(setName)}/items`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),
  updateUiComment: (
    setName: string,
    commentId: string,
    payload: { status?: 'open' | 'resolved'; body?: string },
  ) =>
    fetchJson<{ comment: UiComment }>(
      `/api/comments/sets/${encodeURIComponent(setName)}/items/${encodeURIComponent(commentId)}`,
      {
        method: 'PATCH',
        body: JSON.stringify(payload),
      },
    ),
  deleteUiComment: (setName: string, commentId: string) =>
    fetchJson<{ ok: boolean }>(
      `/api/comments/sets/${encodeURIComponent(setName)}/items/${encodeURIComponent(commentId)}`,
      { method: 'DELETE' },
    ),
  addCommentReply: (
    setName: string,
    commentId: string,
    payload: { body: string; author?: string; author_type?: 'user' | 'agent' },
  ) =>
    fetchJson<{ reply: CommentReply }>(
      `/api/comments/sets/${encodeURIComponent(setName)}/items/${encodeURIComponent(commentId)}/replies`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),

  // Phase 3: Shared Brain (Memory, Skills, Context Briefs, Discovery, MCP)
  brainMemories: (params?: { q?: string; scope?: string; status?: string }) => {
    const usp = new URLSearchParams()
    if (params?.q) usp.set('q', params.q)
    if (params?.scope && params.scope !== 'all') usp.set('scope', params.scope)
    if (params?.status && params.status !== 'all') usp.set('status', params.status)
    const qs = usp.toString()
    return fetchJson<{ memories: BrainMemory[]; memory_dir: string }>(
      qs ? `/api/brain/memories?${qs}` : '/api/brain/memories',
    )
  },
  createBrainMemory: (payload: {
    title: string
    content: string
    scope: 'global' | 'machine' | 'project'
    project?: string
    tags?: string[]
  }) =>
    fetchJson<{ memory: BrainMemory }>('/api/brain/memories', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateBrainMemory: (
    id: string,
    payload: Partial<{
      title: string
      content: string
      scope: 'global' | 'machine' | 'project'
      project: string
      tags: string[]
      status: 'approved' | 'pending_review'
    }>,
  ) =>
    fetchJson<{ memory: BrainMemory }>(`/api/brain/memories/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  deleteBrainMemory: (id: string) =>
    fetchJson<{ ok: boolean }>(`/api/brain/memories/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  brainSkills: () => fetchJson<{ skills: BrainSkill[]; skills_dir: string }>('/api/brain/skills'),
  upsertBrainSkill: (payload: {
    slug: string
    name: string
    description: string
    body: string
    enabled: boolean
    targets: string[]
  }) =>
    fetchJson<{ skill: BrainSkill }>('/api/brain/skills', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  syncBrainSkills: () => fetchJson<{ skills: BrainSkill[] }>('/api/brain/skills/sync', { method: 'POST' }),
  deleteBrainSkill: (slug: string) =>
    fetchJson<{ ok: boolean }>(`/api/brain/skills/${encodeURIComponent(slug)}`, { method: 'DELETE' }),

  brainSearchContext: (q = '', harnessId?: string) => {
    const usp = new URLSearchParams()
    if (q) usp.set('q', q)
    if (harnessId && harnessId !== 'all') usp.set('harness_id', harnessId)
    return fetchJson<{ results: ContextSearchHit[] }>(`/api/brain/context/search?${usp.toString()}`)
  },
  brainHandoffBrief: (threadId: string) =>
    fetchJson<HandoffBrief>(`/api/brain/context/brief/${encodeURIComponent(threadId)}`),
  brainDiscoverSessions: () => fetchJson<{ sessions: DiscoveredSession[] }>('/api/brain/context/discover'),
  brainImportSession: (payload: {
    harness_id: string
    provider_session_id: string
    title?: string
    workspace_path?: string
  }) =>
    fetchJson<{ thread: ChatThread }>('/api/brain/context/import', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  brainMcpStatus: () => fetchJson<McpStatusResponse>('/api/brain/mcp/status'),
  brainRegisterMcp: (harnessId: string) =>
    fetchJson<{ ok: boolean; harness_id: string; config_path: string; status: McpStatusResponse }>(
      `/api/brain/mcp/register/${encodeURIComponent(harnessId)}`,
      { method: 'POST' },
    ),

  // Agent Artifacts (versioned interactive HTML/SVG pages)
  artifacts: (params?: { q?: string; kind?: string; thread_id?: string; include_archived?: boolean }) => {
    const usp = new URLSearchParams()
    if (params?.q) usp.set('q', params.q)
    if (params?.kind && params.kind !== 'all') usp.set('kind', params.kind)
    if (params?.thread_id) usp.set('thread_id', params.thread_id)
    if (params?.include_archived) usp.set('include_archived', 'true')
    const qs = usp.toString()
    return fetchJson<{ artifacts: ArtifactSummary[] }>(qs ? `/api/artifacts?${qs}` : '/api/artifacts')
  },
  getArtifact: (id: string) => fetchJson<{ artifact: ArtifactDetail }>(`/api/artifacts/${encodeURIComponent(id)}`),
  getArtifactVersion: (id: string, version: number) =>
    fetchJson<{ version: ArtifactVersion }>(`/api/artifacts/${encodeURIComponent(id)}/versions/${version}`),
  createArtifact: (payload: {
    title: string
    kind: ArtifactKind
    files: Record<string, string>
    description?: string
    entrypoint?: string
    summary?: string
    author?: string
    author_harness?: string
    thread_id?: string
    message_id?: string
    tags?: string[]
  }) =>
    fetchJson<{ artifact: ArtifactDetail }>('/api/artifacts', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateArtifact: (
    id: string,
    payload: Partial<{
      title: string
      description: string
      pinned: boolean
      archived: boolean
      tags: string[]
    }>,
  ) =>
    fetchJson<{ artifact: ArtifactDetail }>(`/api/artifacts/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  deleteArtifact: (id: string) =>
    fetchJson<{ ok: boolean }>(`/api/artifacts/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  createArtifactVersion: (
    id: string,
    payload: {
      files: Record<string, string>
      delete_files?: string[]
      entrypoint?: string
      summary?: string
      author?: string
      expected_version?: number
      replace_all?: boolean
    },
  ) =>
    fetchJson<{ artifact: ArtifactDetail; version: ArtifactVersion; created: boolean }>(
      `/api/artifacts/${encodeURIComponent(id)}/versions`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),
  restoreArtifactVersion: (id: string, version: number, summary?: string) =>
    fetchJson<{ artifact: ArtifactDetail; version: ArtifactVersion; created: boolean }>(
      `/api/artifacts/${encodeURIComponent(id)}/restore/${version}`,
      {
        method: 'POST',
        body: JSON.stringify({ summary }),
      },
    ),
  artifactRenderUrl: (id: string, version?: number) =>
    version != null
      ? `/api/artifacts/${encodeURIComponent(id)}/versions/${version}/render`
      : `/api/artifacts/${encodeURIComponent(id)}/render`,
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  const idx = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1)
  const val = bytes / 1024 ** idx
  return `${val.toFixed(val >= 100 || idx === 0 ? 0 : 1)} ${units[idx]}`
}

export function formatUptime(seconds: number): string {
  const days = Math.floor(seconds / 86400)
  const hours = Math.floor((seconds % 86400) / 3600)
  const mins = Math.floor((seconds % 3600) / 60)
  if (days > 0) return `${days}d ${hours}h ${mins}m`
  if (hours > 0) return `${hours}h ${mins}m`
  return `${mins}m`
}
