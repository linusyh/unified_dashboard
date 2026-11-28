import type {
  ChatThread,
  CommentReply,
  CommentSetDetail,
  CommentSetsResponse,
  DockerImagesResponse,
  DockerListResponse,
  DockerStats,
  DockerVolumesResponse,
  HarnessStatus,
  HealthInfo,
  NavTab,
  SystemSnapshot,
  TailscaleStatus,
  TmuxSession,
  UiComment,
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

export function wsUrl(path: string): string {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${proto}//${window.location.host}${path}`
}

export const api = {
  health: () => fetchJson<HealthInfo>('/api/health'),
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
  createTerminalSession: (name: string, command?: string, cwd?: string) =>
    fetchJson<{ session: TmuxSession }>('/api/terminal/sessions', {
      method: 'POST',
      body: JSON.stringify({ name, command, cwd }),
    }),
  renameTerminalSession: (oldName: string, newName: string) =>
    fetchJson<{ ok: boolean; old_name: string; new_name: string; session: TmuxSession }>(
      `/api/terminal/sessions/${encodeURIComponent(oldName)}`,
      {
        method: 'PATCH',
        body: JSON.stringify({ new_name: newName }),
      },
    ),
  killTerminalSession: (name: string) =>
    fetchJson<{ ok: boolean }>(`/api/terminal/sessions/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    }),

  chatThreads: (harnessId?: string) =>
    fetchJson<{ threads: ChatThread[] }>(
      harnessId ? `/api/chat/threads?harness_id=${encodeURIComponent(harnessId)}` : '/api/chat/threads',
    ),
  createChatThread: (payload: {
    harness_id: string
    title?: string
    workspace_path?: string
    model?: string
  }) =>
    fetchJson<{ thread: ChatThread }>('/api/chat/threads', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  getChatThread: (threadId: string) =>
    fetchJson<{ thread: ChatThread }>(`/api/chat/threads/${encodeURIComponent(threadId)}`),
  syncChatThread: (threadId: string) =>
    fetchJson<{ thread: ChatThread }>(`/api/chat/threads/${encodeURIComponent(threadId)}/sync`, {
      method: 'POST',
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
    fetchJson<{ session: TmuxSession; command: string }>(
      `/api/chat/threads/${encodeURIComponent(threadId)}/terminal`,
      { method: 'POST' },
    ),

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
