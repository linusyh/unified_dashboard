export interface GpuMetric {
  index: number
  vendor?: 'nvidia' | 'amd' | string
  name: string
  utilization_percent: number | null
  memory_used_mb: number
  memory_total_mb: number
  memory_percent: number
  temperature_c: number | null
  power_draw_w: number | null
}

export interface DiskMetric {
  device: string
  mountpoint: string
  fstype: string
  total_bytes: number
  used_bytes: number
  free_bytes: number
  percent: number
}

export interface TempMetric {
  chip: string
  label: string
  current_c: number
  high_c: number | null
  critical_c: number | null
}

export interface ProcessMetric {
  pid: number
  name: string
  username: string
  cpu_percent: number
  memory_percent: number
  status: string
}

export interface SystemSnapshot {
  timestamp: number
  host: {
    hostname: string
    system: string
    release: string
    machine: string
    uptime_seconds: number
    load_avg: [number, number, number]
  }
  cpu: {
    percent: number
    per_core: number[]
    logical_cores: number
    physical_cores: number
    freq_mhz: number | null
  }
  memory: {
    total_bytes: number
    used_bytes: number
    available_bytes: number
    percent: number
  }
  swap: {
    total_bytes: number
    used_bytes: number
    percent: number
  }
  network: {
    bytes_sent: number
    bytes_recv: number
    tx_bytes_per_sec: number
    rx_bytes_per_sec: number
  }
  disks: DiskMetric[]
  temperatures: TempMetric[]
  gpus: GpuMetric[]
  top_processes: ProcessMetric[]
}

export interface TailscaleStatus {
  installed: boolean
  running: boolean
  backend_state: string
  hostname: string | null
  dns_name: string | null
  tailscale_ips: string[]
  serve_status: string | null
  hint: string | null
}

export interface DockerContainer {
  id: string
  full_id: string
  name: string
  image: string
  status: string
  health: string | null
  started_at: string | null
  ports: string[]
}

export interface DockerListResponse {
  available: boolean
  error: string | null
  hint: string | null
  containers: DockerContainer[]
}

export interface DockerStats {
  id: string
  name: string
  cpu_percent: number
  memory_usage_bytes: number
  memory_limit_bytes: number
  memory_percent: number
}

export interface DockerImage {
  id: string
  full_id: string
  tags: string[]
  size_bytes: number
  created: string | null
  architecture: string | null
}

export interface DockerImagesResponse {
  available: boolean
  error: string | null
  images: DockerImage[]
}

export interface DockerVolume {
  name: string
  driver: string
  mountpoint: string
  created_at: string | null
  scope: string
  labels: Record<string, string>
}

export interface DockerVolumesResponse {
  available: boolean
  error: string | null
  volumes: DockerVolume[]
}

export interface HarnessStatus {
  id: string
  name: string
  vendor: string
  description: string
  installed: boolean
  binary_path: string | null
  version: string | null
  authenticated: boolean
  status_label: string
  account: string | null
  subscription: string | null
  login_command: string | null
  launch_command: string | null
  supports_terminal: boolean
  message: string
  details: Record<string, unknown>
}

export interface TmuxSession {
  name: string
  windows: number
  attached: boolean
  created: number
  current_command: string
  current_path: string
  /** Unix seconds of the last pane output (tmux `session_activity`); 0 if unknown. */
  activity?: number
  /** Unix seconds of the last client attach (tmux `session_last_attached`); 0 if never. */
  last_attached?: number
  /** max(activity, last_attached): when the session was last used. */
  last_used?: number
  /** tmux session id (`$N`), stable across renames. */
  session_id?: string | null
  /** Resolved harness: `@aod_harness` tag, else the CLI running in the pane, else the name prefix. */
  harness?: 'claude' | 'codex' | 'opencode' | 'antigravity' | 'hermes' | 'shell' | null
  /** Chat thread this session belongs to (`@aod_thread` tag, or matched by provider session). */
  thread_id?: string | null
  /** Provider session id of the agent CLI running in the pane, when it can be determined. */
  provider_session_id?: string | null
}

export interface HealthInfo {
  status: string
  app: string
  version: string
  phase: number
  tailscale_user: string | null
  data_dir?: string
  /** Default working directory for new chats (AOD_DEFAULT_CWD on the backend). */
  default_cwd?: string
}

export interface ChatToolEvent {
  id: string
  name: string
  summary: string
  status: 'running' | 'done' | 'error'
  output: string
}

export interface ChatMessage {
  id: string
  thread_id: string
  /** 'system': written by the harness, e.g. a context-compaction summary (see `meta`). */
  role: 'user' | 'assistant' | 'system'
  content: string
  reasoning: string
  tool_events: ChatToolEvent[]
  status: 'streaming' | 'complete' | 'error' | 'cancelled'
  error: string | null
  created_at: number
  /** Sent while another turn was running; waiting for the harness to pick it up. */
  queued?: boolean
  meta?: { kind?: 'compaction'; trigger?: string; pre_tokens?: number; post_tokens?: number }
}

export type PermissionMode = 'auto' | 'acceptEdits' | 'plan' | 'bypass'
export type EffortLevel = '' | 'low' | 'medium' | 'high' | 'xhigh' | 'max'

export interface ChatModelOption {
  id: string
  label: string
}

export interface ChatModelsResponse {
  models: Record<string, ChatModelOption[]>
  efforts: string[]
}

export type ChatEngine = 'legacy' | 'live'
export type PermissionDecision = 'allow_once' | 'allow_always' | 'deny'

export interface EngineCapabilities {
  shared_terminal: boolean
  permission_prompts: boolean
  token_streaming: boolean
  list_sessions: boolean
}

export interface ChatEnginesResponse {
  engines: Record<string, EngineCapabilities>
}

export interface PendingPermission {
  request_id: string
  tool: string
  summary: string
  options: string[]
}

export interface NativeSessionInfo {
  harness_id: string
  provider_session_id: string
  title: string
  workspace: string | null
  updated_at: number | null
  message_count: number | null
  thread_id: string | null
}

export interface NativeSessionsResponse {
  sessions: NativeSessionInfo[]
  errors: Record<string, string>
}

export interface ChatThread {
  id: string
  harness_id: string
  title: string
  workspace_path: string
  model: string | null
  effort?: string | null
  permission_mode: PermissionMode
  archived?: boolean
  provider_session_id: string | null
  forked_from_thread_id?: string | null
  forked_from_message_id?: string | null
  status: 'idle' | 'running'
  engine?: ChatEngine
  /** Other agents may message this thread (agent-to-agent messaging opt-in). */
  accept_agent_messages?: boolean
  /** IAM permission: allow this agent thread to spawn new agent threads via Shared Brain. */
  can_spawn_agents?: boolean
  /** Present on WebSocket `sync` snapshots while a live turn waits on a permission answer. */
  pending_permissions?: PendingPermission[]
  total_cost_usd: number
  input_tokens: number
  output_tokens: number
  created_at: number
  updated_at: number
  messages?: ChatMessage[]
}

export interface CommentReply {
  id: string
  author: string
  author_type: 'user' | 'agent'
  body: string
  created_at: number
}

export interface UiComment {
  id: string
  tab: NavTab
  selector: string
  element_tag: string
  element_label: string
  element_text: string
  rect: { x?: number; y?: number; width?: number; height?: number }
  author: string
  body: string
  status: 'open' | 'resolved'
  created_at: number
  updated_at: number
  replies: CommentReply[]
}

export interface CommentSetSummary {
  name: string
  description: string
  file_path: string
  total_count: number
  open_count: number
  updated_at: number
}

export interface CommentSetsResponse {
  active_set: string
  comments_dir: string
  sets: CommentSetSummary[]
}

export interface CommentSetDetail {
  name: string
  description: string
  file_path: string
  created_at: number
  updated_at: number
  comments: UiComment[]
}

export interface BrainMemory {
  id: string
  title: string
  scope: 'global' | 'machine' | 'project'
  project: string | null
  author: string
  status: 'approved' | 'pending_review'
  tags: string[]
  content: string
  file_path: string
  created_at: number
  updated_at: number
}

export interface BrainSkill {
  slug: string
  name: string
  description: string
  body: string
  enabled: boolean
  targets: string[]
  file_path: string
  updated_at: number
  sync_status: Record<string, 'synced' | 'pending' | 'disabled' | 'stale' | 'conflict'>
}

export interface ContextSearchHit {
  id: string
  harness_id: string
  title: string
  workspace_path: string
  provider_session_id: string | null
  message_count: number
  updated_at: number
  snippet: string
  score: number
}

export interface HandoffBrief {
  thread_id: string
  harness_id: string
  title: string
  workspace_path: string
  message_count: number
  brief_markdown: string
}

export interface DiscoveredSession {
  harness_id: string
  provider_session_id: string
  title: string
  workspace_path: string
  message_count: number
  updated_at: number
  already_imported: boolean
}

export interface McpStatusResponse {
  spec: {
    server_name: string
    command: string
    args: string[]
    cwd: string
    env: Record<string, string>
  }
  tools: Array<{ name: string; description: string }>
  harnesses: Array<{ id: string; name: string; config_path: string; registered: boolean }>
}

export type ThemeMode = 'dark' | 'light'
export type AccentColor = 'green' | 'orange' | 'purple' | 'cyan'

export type NavTab = 'overview' | 'chat' | 'artifacts' | 'brain' | 'terminal' | 'files' | 'desktop' | 'voice' | 'harnesses' | 'docker' | 'system'

export type ArtifactKind = 'html' | 'svg'

export interface ArtifactFileManifest {
  path: string
  sha256: string
  size: number
}

export interface ArtifactVersion {
  id: string
  artifact_id: string
  version: number
  parent_version: number | null
  entrypoint: string
  manifest: ArtifactFileManifest[]
  content_hash: string
  summary: string
  author: string
  thread_id: string | null
  message_id: string | null
  created_at: number
  files?: Record<string, string>
}

export interface ArtifactSummary {
  id: string
  slug: string
  title: string
  description: string
  kind: ArtifactKind
  latest_version: number
  thread_id: string | null
  author_harness: string
  pinned: boolean
  archived: boolean
  tags: string[]
  created_at: number
  updated_at: number
}

export interface ArtifactDetail extends ArtifactSummary {
  versions: ArtifactVersion[]
  current_version: ArtifactVersion | null
}
/** A message between agent threads (`shared-brain send` / MCP send_agent_message). */
export interface AgentMessage {
  id: string
  from_thread_id: string | null
  from_harness: string | null
  from_label: string
  to_thread_id: string
  body: string
  hop: number
  auto_reply: boolean
  in_reply_to: string | null
  status: 'queued' | 'delivering' | 'answered' | 'failed' | 'rejected'
  error: string | null
  attempts: number
  reply_message_id: string | null
  reply_text: string | null
  created_at: number
  delivered_at: number | null
  answered_at: number | null
}

/** Remote shared-brain MCP access token (the secret itself is only returned once, on creation). */
export type McpTokenScope = 'read' | 'write'
export interface McpToken {
  id: string
  name: string
  scope: McpTokenScope
  created_at: number
  last_used_at: number | null
  /** Last 4 characters of the token, to tell tokens apart. */
  hint: string
}

/** File manager (Files tab). */
export interface FileEntry {
  name: string
  path: string
  type: 'dir' | 'file' | 'symlink' | 'symlink-dir' | 'other'
  size: number
  mtime: number
  mode: string
  target?: string | null
  /** Why the file manager refuses this entry (credential location), or null. */
  blocked: string | null
}
export interface FileListing {
  path: string
  parent: string | null
  writable: boolean
  home: string
  entries: FileEntry[]
}
export interface FileContent {
  path: string
  size: number
  mtime: number
  binary: boolean
  truncated: boolean
  content: string | null
  writable: boolean
}

export interface CleanupSession {
  name: string
  harness: string | null
  created: number | null
  last_activity: number | null
  last_attached: number | null
  idle_seconds: number
  attached: boolean
  current_command: string | null
  current_path: string | null
  programs: string[]
  process_count: number
  memory_resident: number
  memory_swap: number
  memory_total: number
  created_by_dashboard: boolean
  thread_id: string | null
  thread_title: string | null
  thread_status: string | null
  /** Reasons the session is left alone unless selected explicitly. */
  protected: string[]
  /** Set when the session can never be ended here (e.g. it runs the dashboard backend). */
  blocked: string | null
}

export interface CleanupInventory {
  sessions: CleanupSession[]
  total_memory: number
  measured_at: number
}

export interface CleanupResult {
  ended: Array<{ name: string; memory_total: number }>
  refused: Array<{ name: string; reason: string }>
  freed_estimate: number
}

export interface VoiceStatus {
  status: 'ready' | 'loading' | 'stopped' | 'not_installed' | 'error'
  error: string | null
  model: string
}

export interface VoiceContext {
  text: string
  summary: string
  terms: string[]
}

export interface VoiceClip {
  id: string
  created_at: number
  seconds: number
  context: string
  terms: string[]
  summary: string
  partial: string
  final: string
  reference: string
  results?: Array<{
    variant: 'none' | 'terms' | 'summary' | 'both'
    text: string
    wer: number | null
    term_hits: number
    terms_spoken: number
  }>
}

/** One tunable setting, described by the speech server so the page need not know the engine. */
export interface TtsKnob {
  name: string
  label: string
  kind: 'float' | 'int' | 'bool' | 'choice'
  default: number | boolean | string
  min: number | null
  max: number | null
  step: number | null
  options: string[]
  hint: string
}

export type TtsOpts = Record<string, number | boolean | string>

export interface TtsStatus {
  status: 'ready' | 'loading' | 'stopped' | 'not_installed' | 'error'
  error: string | null
  engine: string
  device: string
  voice: string
  voices: string[]
  /** Voice name -> one-line description. Empty until the engine has loaded. */
  notes: Record<string, string>
  /** The voices worth starting from: neutral readers rather than characters. */
  recommended: string[]
  languages: string[]
  knobs: TtsKnob[]
  defaults: TtsOpts
  configured_engine: string
  configured_voice: string
  /** The sampling options saved for the configured engine; read-aloud uses these. */
  configured_opts: TtsOpts
}

/** One synthesis, with how long it took, for comparing settings. */
export interface SpokenClip {
  blob: Blob
  synthSeconds: number
  audioSeconds: number
  rtf: number
}

export interface SpeechSegments {
  segments: string[]
}
