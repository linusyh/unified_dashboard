import {
  Archive,
  ArchiveRestore,
  ArrowDownToLine,
  ArrowLeft,
  ArrowUpToLine,
  AtSign,
  Bot,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  Columns2,
  Copy,
  Cpu,
  FolderOpen,
  Gauge,
  GitFork,
  History,
  Hourglass,
  ImagePlus,
  Layers,
  Link2,
  Loader2,
  Menu,
  MessageSquare,
  MessageSquarePlus,
  Mic,
  Minimize2,
  MoreHorizontal,
  PanelLeftClose,
  PanelLeftOpen,
  Pencil,
  Send,
  Speaker,
  Shield,
  SlidersHorizontal,
  Square,
  Terminal,
  Trash2,
  Wrench,
  X,
  XCircle,
} from 'lucide-react'
import { splitUserMessage, type MessageRef } from '../utils/handoff'
import { IMAGE_ACCEPT, imageFiles, MAX_CHAT_IMAGES, prepareImage } from '../utils/images'
import { memo, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { api, errorText, wsUrl } from '../api/client'
import { useDictation } from '../hooks/useDictation'
import { useSpeech, type SpeechState } from '../hooks/useSpeech'
import type {
  ChatEngine,
  ChatMessage,
  ChatModelOption,
  ChatThread,
  ChatToolEvent,
  EngineCapabilities,
  HarnessStatus,
  PendingPermission,
} from '../types/api'
import {
  SwitchToLiveButton,
  PermissionCard,
  type PermissionCardState,
  ResumeSessionPicker,
  TerminalDialogCard,
} from './LiveEngineParts'
import { ThreadTerminal } from './ThreadTerminal'
import { ChatSplitLayout } from './ChatSplitLayout'
import { AgentEnvelopeView, AgentInboxButton, parseAgentEnvelope } from './AgentMessaging'
import { ImageBaseContext, LocalImage } from './ChatImage'
import { MarkdownMessage } from './MarkdownMessage'
import { HarnessIcon } from './HarnessIcon'
import { ThreadIdChip } from './ThreadIdChip'

interface ChatViewProps {
  harnesses: HarnessStatus[]
  threads: ChatThread[]
  activeThreadId: string | null
  showThreadList: boolean
  onShowThreadList: () => void
  onSelectThread: (id: string | null, keepListOpen?: boolean) => void
  onRefreshThreads: () => Promise<void>
  onAttachTerminalSession: (sessionName: string) => void
}

const HARNESS_BADGE: Record<string, string> = {
  claude: 'bg-amber-500/15 text-amber-300 border-amber-500/30',
  codex: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30',
  antigravity: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/30',
  opencode: 'bg-violet-500/15 text-violet-300 border-violet-500/30',
  hermes: 'bg-rose-500/15 text-rose-300 border-rose-500/30',
}

// Live-thread terminal handoffs ('shared': the terminal attached to the same live writer;
// 'owned': the terminal now holds the session until the next chat send). Module-level so the
// note survives ChatView unmounting while the user is on the Terminal tab.
const terminalHandoffs = new Map<string, 'shared' | 'owned'>()
/** Threads showing their terminal instead of the chat transcript: thread id -> tmux session name. */
const terminalViews = new Map<string, string>()

// Desktop thread-list collapse state, remembered across reloads.
const LIST_COLLAPSED_KEY = 'aod.chat.threadListCollapsed'

function readListCollapsed(): boolean {
  try {
    return window.localStorage.getItem(LIST_COLLAPSED_KEY) === '1'
  } catch {
    return false
  }
}

function writeListCollapsed(collapsed: boolean) {
  try {
    window.localStorage.setItem(LIST_COLLAPSED_KEY, collapsed ? '1' : '0')
  } catch {
    // storage unavailable (private mode, quota): the state just won't persist
  }
}

// Per-thread unsubmitted composer draft, private to each thread and persisted across reloads/restarts.
const DRAFT_KEY_PREFIX = 'aod.chat.draft.'

function readChatDraft(threadId: string | null): string {
  if (!threadId) return ''
  try {
    return window.localStorage.getItem(DRAFT_KEY_PREFIX + threadId) ?? ''
  } catch {
    return ''
  }
}

function writeChatDraft(threadId: string | null, text: string) {
  if (!threadId) return
  try {
    if (text) window.localStorage.setItem(DRAFT_KEY_PREFIX + threadId, text)
    else window.localStorage.removeItem(DRAFT_KEY_PREFIX + threadId)
  } catch {
    // storage unavailable (private mode, quota): the draft just won't persist
  }
}

const FOCUS_RING = 'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-cyan-500/60'

/** Space above one of the user's messages when stepping to it. */
const MY_MESSAGE_MARGIN = 12
/** How long the jump buttons stay up after a previous / next tap (repeated taps restart it). */
const MY_MESSAGE_HOLD_MS = 3000

function viewSwitchClass(on: boolean): string {
  return `inline-flex min-h-7 flex-1 items-center justify-center gap-1.5 rounded-md px-2.5 text-xs font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${FOCUS_RING} ${
    on ? 'bg-cyan-500/20 text-cyan-100' : 'text-slate-400 hover:text-slate-100'
  }`
}

// Chat header actions share one look so none reads as dimmed or disabled by accident.
const HEADER_BTN_BASE = `inline-flex min-h-11 items-center gap-2 rounded-lg border px-2.5 py-1.5 text-sm font-medium transition-colors @max-chat:w-full @max-chat:justify-start @max-chat:border-transparent @chat:min-h-0 @chat:gap-1.5 @chat:text-xs ${FOCUS_RING}`
const HEADER_BTN = `${HEADER_BTN_BASE} hover:bg-slate-800 border-slate-800 text-slate-300 hover:text-slate-100 disabled:opacity-60 disabled:cursor-not-allowed @chat:bg-slate-900`

/** The assistant message a sync snapshot's pending permissions belong to (the streaming one). */
function pendingPermissionTarget(msgs: ChatMessage[]): string | null {
  for (let i = msgs.length - 1; i >= 0; i -= 1) {
    if (msgs[i].role === 'assistant' && msgs[i].status === 'streaming' && !msgs[i].queued) return msgs[i].id
  }
  const last = msgs[msgs.length - 1]
  return last && last.role === 'assistant' ? last.id : null
}

/** Rebuild permission cards from a snapshot: keep resolved cards for messages still shown,
 * replace pending ones with exactly what the server says is pending. */
function permissionsFromSnapshot(
  prev: Record<string, PermissionCardState[]>,
  msgs: ChatMessage[],
  pending: PendingPermission[] | undefined,
): Record<string, PermissionCardState[]> {
  const ids = new Set(msgs.map((m) => m.id))
  const pendingIds = new Set((pending ?? []).map((p) => p.request_id))
  const next: Record<string, PermissionCardState[]> = {}
  for (const [mid, cards] of Object.entries(prev)) {
    if (!ids.has(mid)) continue
    const kept = cards
      .filter((c) => !pendingIds.has(c.request_id))
      // A prompt that was pending before but no longer is got answered elsewhere (or the turn moved on).
      .map((c) => (c.decision ? c : { ...c, decision: 'expired', sending: null }))
    if (kept.length > 0) next[mid] = kept
  }
  const target = pendingPermissionTarget(msgs)
  if (target && pending && pending.length > 0) {
    next[target] = [...(next[target] ?? []), ...pending.map((p) => ({ ...p, decision: null, sending: null }))]
  }
  return next
}

/** `sync` snapshots of hosted-TUI threads carry the dialog the terminal is showing, if any. */
type ThreadWithDialog = ChatThread & { awaiting_terminal?: { active: boolean; summary?: string } | null }

function shortHarnessLabel(id: string): string {
  if (id === 'antigravity') return 'AGY'
  if (id === 'opencode') return 'OpenCode'
  if (id === 'hermes') return 'Hermes'
  return id
}

function ToolCard({ tool }: { tool: ChatToolEvent }) {
  const [open, setOpen] = useState(false)
  return (
    <div className="rounded-lg bg-slate-950/80 border border-slate-800/90 text-xs overflow-hidden">
      <button
        onClick={() => setOpen((v) => !v)}
        className="w-full flex items-center justify-between gap-2 px-3 py-2 text-left hover:bg-slate-900/60"
      >
        <span className="flex items-center gap-2 min-w-0">
          {open ? <ChevronDown className="h-3.5 w-3.5 text-slate-500 shrink-0" /> : <ChevronRight className="h-3.5 w-3.5 text-slate-500 shrink-0" />}
          <Wrench className="h-3.5 w-3.5 text-cyan-400 shrink-0" />
          <span className="font-semibold text-slate-200 shrink-0">{tool.name}</span>
          <span className="font-mono text-[11px] text-slate-400 truncate">{tool.summary}</span>
        </span>
        <span className="shrink-0">
          {tool.status === 'running' ? (
            <Loader2 className="h-3.5 w-3.5 text-amber-400 animate-spin" />
          ) : tool.status === 'error' ? (
            <XCircle className="h-3.5 w-3.5 text-rose-400" />
          ) : (
            <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />
          )}
        </span>
      </button>
      {open && tool.output && (
        <pre className="px-3 py-2 border-t border-slate-800/80 bg-black/40 font-mono text-[11px] text-slate-300 whitespace-pre-wrap break-all max-h-60 overflow-y-auto">
          {tool.output}
        </pre>
      )}
    </div>
  )
}

/** Above this many tool calls a message shows them as one collapsible group. */
const TOOL_GROUP_MIN = 4
const TOOL_GROUP_PAGE = 50
const TOOL_GROUP_LIVE = 3

/**
 * A message's tool calls. Many calls (an agent working through a task can make hundreds in one
 * reply) collapse into one row with a breakdown by tool; while the reply streams, its latest
 * calls stay visible under the row. Expanded, calls render a page at a time.
 */
function compactTokens(n: number): string {
  return n >= 1000 ? `${Math.round(n / 1000)}k` : String(n)
}

/** A harness-written note (a context-compaction summary): a divider that expands to the text. */
function SystemNote({ m }: { m: ChatMessage }) {
  const [open, setOpen] = useState(false)
  const meta = m.meta ?? {}
  const compaction = meta.kind === 'compaction'
  const detail = [
    meta.trigger === 'manual' ? 'manual' : compaction ? 'automatic' : '',
    meta.pre_tokens != null && meta.post_tokens != null
      ? `${compactTokens(meta.pre_tokens)} → ${compactTokens(meta.post_tokens)} tokens`
      : '',
  ].filter(Boolean)
  return (
    <div data-msg-role="system" className={compaction ? 'py-2.5' : 'py-2'}>
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className={`group flex w-full items-center gap-3 ${
          compaction ? 'text-sm' : 'text-xs font-medium text-slate-300 hover:text-slate-100'
        }`}
      >
        <span
          className={`h-px flex-1 transition-colors ${
            compaction
              ? 'bg-amber-500/45 group-hover:bg-amber-400/70'
              : 'bg-slate-700/80 group-hover:bg-slate-600'
          }`}
        />
        <span
          className={`inline-flex max-w-full flex-wrap items-center justify-center rounded-full border transition-colors ${
            compaction
              ? 'gap-x-2 gap-y-0.5 border-amber-400/50 bg-amber-500/15 px-3.5 py-1.5 font-medium text-amber-200 shadow-xs group-hover:border-amber-400/75 group-hover:bg-amber-500/20'
              : 'gap-x-1.5 gap-y-0.5 border-slate-700/90 bg-slate-900/90 px-3 py-1 group-hover:border-slate-600 group-hover:bg-slate-800/80'
          }`}
        >
          <ChevronRight
            className={`shrink-0 transition-transform ${compaction ? 'h-4 w-4 text-amber-300' : 'h-3.5 w-3.5 text-slate-400'} ${
              open ? 'rotate-90' : ''
            }`}
          />
          {compaction && <Minimize2 className="h-3.5 w-3.5 shrink-0 text-amber-300" />}
          <span className={compaction ? 'font-semibold' : ''}>
            {compaction ? 'Context compacted' : 'Harness note'}
          </span>
          {detail.length > 0 && (
            <>
              <span className={compaction ? 'text-amber-300/60' : 'text-slate-500'} aria-hidden>
                ·
              </span>
              <span className={`tabular-nums ${compaction ? 'text-slate-100' : 'text-slate-300'}`}>
                {detail.join(' · ')}
              </span>
            </>
          )}
        </span>
        <span
          className={`h-px flex-1 transition-colors ${
            compaction
              ? 'bg-amber-500/45 group-hover:bg-amber-400/70'
              : 'bg-slate-700/80 group-hover:bg-slate-600'
          }`}
        />
      </button>
      {open && (
        <div
          className={`mt-2.5 rounded-xl border px-4 py-3 text-slate-200 ${
            compaction
              ? 'border-amber-500/40 bg-amber-500/5'
              : 'border-dashed border-slate-700 bg-slate-950/70'
          }`}
        >
          <div className={`mb-2 text-xs ${compaction ? 'font-medium text-amber-300' : 'text-slate-400'}`}>
            {compaction
              ? 'Summary the harness wrote when it compacted its context. Not sent by you.'
              : 'Written by the harness.'}
          </div>
          <MarkdownMessage content={m.content} />
        </div>
      )}
    </div>
  )
}

const WORKING_VERBS = [
  'Thinking', 'Inventing', 'Pondering', 'Tinkering', 'Brewing', 'Untangling', 'Scheming', 'Noodling',
  'Assembling', 'Conjuring', 'Mulling', 'Crafting', 'Puzzling', 'Wrangling', 'Percolating', 'Sketching',
]
// None of these has an emoji form (✳ U+2733 does: iOS drew it as a green emoji tile).
const WORKING_GLYPHS = ['·', '✢', '✶', '✻', '✽', '✻', '✶', '✢']

function formatElapsed(s: number): string {
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  return m < 60 ? `${m}m ${s % 60}s` : `${Math.floor(m / 60)}h ${m % 60}m`
}

/** Shown under the reply while its turn runs: a cycling glyph, a rotating verb, elapsed time. */
function WorkingIndicator({ since, waiting }: { since: number; waiting: boolean }) {
  const [tick, setTick] = useState(0)
  useEffect(() => {
    const id = window.setInterval(() => setTick((t) => t + 1), 280)
    return () => window.clearInterval(id)
  }, [])
  // created_at is in seconds; start the verb list at a random place per turn.
  const startMs = since > 1e12 ? since : since * 1000
  const elapsed = Math.max(0, Math.floor((Date.now() - startMs) / 1000))
  const verb = WORKING_VERBS[(Math.floor(startMs / 1000) + Math.floor(elapsed / 6)) % WORKING_VERBS.length]
  return (
    <div
      role="status"
      aria-live="off"
      data-working-indicator
      className="flex items-center gap-2 px-1 pt-1 text-xs text-slate-400"
    >
      <span aria-hidden className="inline-block w-3.5 text-center text-sm leading-none text-cyan-400 motion-reduce:hidden">
        {WORKING_GLYPHS[tick % WORKING_GLYPHS.length]}
      </span>
      <span className={waiting ? 'text-amber-300' : 'aod-shimmer'}>
        {waiting ? 'Waiting for your answer…' : `${verb}…`}
      </span>
      <span className="tabular-nums text-slate-500">{formatElapsed(elapsed)}</span>
    </div>
  )
}

function ToolGroup({ tools, streaming }: { tools: ChatToolEvent[]; streaming: boolean }) {
  const [open, setOpen] = useState(false)
  const [shown, setShown] = useState(TOOL_GROUP_PAGE)
  if (tools.length < TOOL_GROUP_MIN) {
    return (
      <div className="space-y-1.5">
        {tools.map((t) => (
          <ToolCard key={t.id} tool={t} />
        ))}
      </div>
    )
  }
  const counts = new Map<string, number>()
  let errors = 0
  let running = 0
  for (const t of tools) {
    counts.set(t.name, (counts.get(t.name) ?? 0) + 1)
    if (t.status === 'error') errors++
    else if (t.status === 'running') running++
  }
  const byUse = [...counts.entries()].sort((a, b) => b[1] - a[1])
  const top = byUse.slice(0, 3)
  const live = !open && streaming ? tools.slice(-TOOL_GROUP_LIVE) : []
  return (
    <div className="space-y-1.5">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="flex w-full items-center gap-2 rounded-lg border border-slate-800/90 bg-slate-950/80 px-3 py-2 text-left text-xs hover:bg-slate-900/60"
      >
        {open ? (
          <ChevronDown className="h-3.5 w-3.5 shrink-0 text-slate-500" />
        ) : (
          <ChevronRight className="h-3.5 w-3.5 shrink-0 text-slate-500" />
        )}
        <Wrench className="h-3.5 w-3.5 shrink-0 text-cyan-400" />
        <span className="shrink-0 font-semibold text-slate-200">{tools.length} tool calls</span>
        <span className="min-w-0 truncate text-[11px] text-slate-400">
          {top.map(([name, n]) => `${name} ×${n}`).join(' · ')}
          {byUse.length > top.length ? ` · +${byUse.length - top.length} more` : ''}
        </span>
        <span className="ml-auto flex shrink-0 items-center gap-1.5">
          {errors > 0 && (
            <span className="inline-flex items-center gap-1 text-[11px] text-rose-300">
              <XCircle className="h-3.5 w-3.5" />
              {errors}
            </span>
          )}
          {running > 0 ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin text-amber-400" />
          ) : (
            errors === 0 && <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />
          )}
        </span>
      </button>
      {open && (
        <div className="space-y-1.5 border-l border-slate-800 pl-2">
          {tools.slice(0, shown).map((t) => (
            <ToolCard key={t.id} tool={t} />
          ))}
          {tools.length > shown && (
            <button
              type="button"
              onClick={() => setShown((n) => n + TOOL_GROUP_PAGE)}
              className="w-full rounded-md border border-dashed border-slate-800 px-3 py-1.5 text-[11px] text-slate-400 hover:bg-slate-900/60 hover:text-slate-200"
            >
              Show {Math.min(TOOL_GROUP_PAGE, tools.length - shown)} more of {tools.length - shown}
            </button>
          )}
        </div>
      )}
      {live.map((t) => (
        <ToolCard key={t.id} tool={t} />
      ))}
    </div>
  )
}

function ReasoningBlock({ text }: { text: string }) {
  const [open, setOpen] = useState(false)
  if (!text.trim()) return null
  return (
    <div className="rounded-lg bg-slate-950/60 border border-slate-800/70 text-xs">
      <button
        onClick={() => setOpen((v) => !v)}
        className="w-full flex items-center gap-1.5 px-3 py-1.5 text-slate-400 hover:text-slate-200"
      >
        {open ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
        <span>Reasoning</span>
      </button>
      {open && (
        <div className="px-3 pb-2.5 text-[11px] text-slate-400 whitespace-pre-wrap leading-relaxed max-h-56 overflow-y-auto">
          {text}
        </div>
      )}
    </div>
  )
}

/** An `@ref(...)` in a user message, shown as a link to the referenced thread. */
function RefChip({ r, onOpenThread }: { r: MessageRef; onOpenThread?: (threadId: string) => void }) {
  const label = r.title || `thread ${r.threadId.slice(0, 6)}`
  const what = r.msgId ? (r.mode === 'context' ? 'message + brief' : 'message') : 'thread brief'
  return (
    <button
      type="button"
      onClick={() => onOpenThread?.(r.threadId)}
      title={`Referenced ${what}: ${r.harness ? `${r.harness} · ` : ''}thread ${r.threadId}${r.msgId ? ` · msg ${r.msgId}` : ''}`}
      className="mx-0.5 inline-flex max-w-full items-center gap-1 rounded-md border border-cyan-500/30 bg-cyan-500/10 px-1.5 py-px align-baseline text-[12px] text-cyan-200 hover:bg-cyan-500/20 hover:text-cyan-100"
    >
      <Link2 className="h-3 w-3 shrink-0" />
      <span className="truncate">{label}</span>
      {r.msgId && <span className="shrink-0 font-mono text-[10px] text-cyan-300/70">#{r.msgId.slice(0, 6)}</span>}
    </button>
  )
}

function MessageContent({
  content,
  role,
  streaming,
  onOpenThread,
}: {
  content: string
  role: ChatMessage['role']
  streaming: boolean
  onOpenThread?: (threadId: string) => void
}) {
  if (role === 'user') {
    const envelope = parseAgentEnvelope(content)
    if (envelope) return <AgentEnvelopeView envelope={envelope} onOpenThread={onOpenThread} />
    const segments = splitUserMessage(content)
    if (segments) {
      return (
        <div className="text-sm leading-relaxed text-slate-100 whitespace-pre-wrap break-words">
          {segments.map((seg, i) =>
            seg.kind === 'text' ? (
              seg.text
            ) : seg.kind === 'ref' ? (
              <RefChip key={i} r={seg.ref} onOpenThread={onOpenThread} />
            ) : null,
          )}
          {segments.some((seg) => seg.kind === 'image') && (
            <div className="flex flex-wrap gap-x-2 whitespace-normal">
              {segments.map((seg, i) => seg.kind === 'image' && <LocalImage key={i} path={seg.path} small />)}
            </div>
          )}
        </div>
      )
    }
    return <div className="text-sm leading-relaxed text-slate-100 whitespace-pre-wrap break-words">{content}</div>
  }
  return <MarkdownMessage content={content} streaming={streaming} />
}

/** An image in the composer; `path` is set once it is uploaded. */
interface PendingImage {
  id: string
  preview: string
  path: string | null
}

/**
 * One chat surface. `full`: thread list + conversation (the single-pane chat, and phones).
 * `list`: only the thread list (beside split panes). `pane`: only the conversation, in a split pane.
 */
type ChatPanelMode = 'full' | 'list' | 'pane'

interface ChatPanelProps extends ChatViewProps {
  mode?: ChatPanelMode
  /** Split / close buttons shown in the conversation header. */
  paneControls?: ReactNode
}

/** Unified Chat: one conversation, or several side by side / stacked in split panes. */
/**
 * Keep the previous object for every message a new snapshot did not change, so memoized
 * MessageItems skip re-rendering (a thread snapshot is sent on open, on reconnect and on each
 * transcript resync, and is often identical to what is shown).
 */
function reuseUnchanged(prev: ChatMessage[], next: ChatMessage[]): ChatMessage[] {
  if (prev.length === 0) return next
  const byId = new Map(prev.map((m) => [m.id, m]))
  let changed = prev.length !== next.length
  const out = next.map((n, i) => {
    const p = byId.get(n.id)
    if (
      p &&
      p.content === n.content &&
      p.reasoning === n.reasoning &&
      p.status === n.status &&
      p.error === n.error &&
      p.queued === n.queued &&
      p.role === n.role &&
      p.tool_events.length === n.tool_events.length &&
      (p.tool_events.length === 0 || JSON.stringify(p.tool_events) === JSON.stringify(n.tool_events))
    ) {
      if (prev[i] !== p) changed = true
      return p
    }
    changed = true
    return n
  })
  return changed ? out : prev
}

/** Messages rendered when a thread opens; scrolling up renders this many more at a time. */
const TRANSCRIPT_WINDOW = 40

type MessageActions = {
  copyMessageRef: (msgId: string, mode: 'message' | 'context' | 'text', rawText?: string) => void
  toggleMenu: (msgId: string, kind: 'copy' | 'fork') => void
  fork: (msgId: string, targetHarness?: string) => void
  answerPermission: (requestId: string, decision: string) => void
  openThread: (id: string) => void
  openTerminalView: () => Promise<void> | void
  speakMessage: (msgId: string, text: string) => void
  /** Load the speech model before it is needed, so the first Listen does not wait for it. */
  warmSpeech: () => void
}

/**
 * One message of the transcript. Memoized: a long thread (hundreds of messages, thousands of
 * tool rows) only re-renders the messages whose data or menu/copy state changed, not all of
 * them on every keystroke or snapshot. Callbacks come through a stable ref.
 */
const MessageItem = memo(function MessageItem({
  m,
  isLast,
  harnessId,
  harnessIds,
  openMenuKind,
  copied,
  forkingAny,
  forkingThis,
  cards,
  speaking,
  wsReady,
  terminalBlocked,
  actions,
}: {
  m: ChatMessage
  isLast: boolean
  harnessId: string
  harnessIds: string[]
  openMenuKind: 'copy' | 'fork' | null
  copied: string | null
  forkingAny: boolean
  forkingThis: boolean
  cards: PermissionCardState[] | undefined
  speaking: SpeechState | null
  wsReady: boolean
  terminalBlocked: boolean
  actions: { current: MessageActions }
}) {
  const act = () => actions.current
  const answerPermission = useCallback((id: string, d: string) => actions.current.answerPermission(id, d), [actions])
  const openThread = useCallback((id: string) => actions.current.openThread(id), [actions])
  if (m.role === 'system') return <SystemNote m={m} />
  const agentEnvelope = m.role === 'user' ? parseAgentEnvelope(m.content) : null
  if (agentEnvelope) return <AgentEnvelopeView envelope={agentEnvelope} onOpenThread={openThread} />
  return (
    <div
            data-msg-role={m.role}
      className={`flex ${m.role === 'user' ? 'justify-end' : 'justify-start'}`}
    >

      <div
        className={`space-y-2 ${
          m.role === 'user'
            ? 'max-w-[85%] lg:max-w-[78%] rounded-2xl rounded-tr-sm bg-cyan-500/15 border border-cyan-500/30 px-4 py-2.5'
            : 'flex-1 min-w-0'
        }`}
      >
        {m.role === 'assistant' && m.reasoning && <ReasoningBlock text={m.reasoning} />}

        {m.role === 'assistant' && m.tool_events.length > 0 && (
          <ToolGroup tools={m.tool_events} streaming={m.status === 'streaming'} />
        )}

        {m.role === 'assistant' && (cards?.length ?? 0) > 0 && (
          <div className="space-y-1.5">
            {cards!.map((c) => (
              <PermissionCard
                key={c.request_id}
                card={c}
                canAnswer={wsReady && m.status === 'streaming'}
                onDecide={answerPermission}
              />
            ))}
          </div>
        )}

        {m.content ? (
          <div className="group/msg">
            <div
              className={
                m.role === 'assistant'
                  ? 'rounded-2xl rounded-tl-sm bg-slate-900/90 border border-slate-800/90 px-4 py-3'
                  : ''
              }
            >
              <MessageContent content={m.content} role={m.role} streaming={m.status === 'streaming'} onOpenThread={openThread} />
            </div>
            {m.status !== 'streaming' && (
              <div
                className={`mt-1 flex flex-wrap items-center gap-1.5 transition-opacity ${
                  openMenuKind ? 'opacity-100' : 'opacity-75 group-hover/msg:opacity-100'
                } ${m.role === 'user' ? 'justify-end' : 'justify-start'}`}
              >
                {m.role === 'assistant' && (
                  <button
                    onClick={() => act().speakMessage(m.id, m.content)}
                    onPointerEnter={() => act().warmSpeech()}
                    onFocus={() => act().warmSpeech()}
                    title={
                      speaking === 'playing'
                        ? 'Stop reading'
                        : speaking === 'loading'
                          ? 'Preparing audio (click to stop)'
                          : 'Read this message aloud'
                    }
                    aria-label={speaking ? 'Stop reading this message' : 'Read this message aloud'}
                    className={`inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-[10px] transition-colors ${
                      speaking
                        ? 'border-cyan-500/40 bg-cyan-500/15 text-cyan-200'
                        : 'border-slate-800/80 bg-slate-900/80 text-slate-400 hover:bg-slate-800 hover:text-slate-100'
                    }`}
                  >
                    {speaking === 'loading' ? (
                      <Loader2 className="h-2.5 w-2.5 animate-spin" />
                    ) : speaking === 'playing' ? (
                      <Square className="h-2.5 w-2.5" />
                    ) : (
                      <Speaker className="h-2.5 w-2.5" />
                    )}
                    {speaking === 'playing' ? 'Stop' : 'Listen'}
                  </button>
                )}

                {/* Split Copy button: default copies message text; dropdown offers Copy Ref & Copy Ref + Context */}
                <div className="relative inline-flex" data-msg-menu-root="true">
                  <div className="inline-flex items-stretch rounded-md bg-slate-900/80 border border-slate-800/80 overflow-hidden">
                    <button
                      onClick={() => act().copyMessageRef(m.id, 'text', m.content)}
                      title="Copy message text"
                      className="inline-flex items-center gap-1 px-2 py-0.5 text-[10px] text-slate-400 hover:bg-slate-800 hover:text-slate-100 transition-colors"
                    >
                      {copied !== null ? (
                        <Check className="h-2.5 w-2.5 text-emerald-400" />
                      ) : (
                        <Copy className="h-2.5 w-2.5" />
                      )}
                      {copied === 'text'
                        ? 'Copied'
                        : copied === 'message'
                          ? 'Copied Ref'
                          : copied === 'context'
                            ? 'Copied Ref + Context'
                            : 'Copy'}
                    </button>
                    <button
                      onClick={() => act().toggleMenu(m.id, 'copy')}
                      title="More copy options (Copy Ref, Copy Ref + Context)"
                      aria-label="More copy options"
                      className="inline-flex items-center px-1 py-0.5 text-slate-400 hover:bg-slate-800 hover:text-cyan-300 border-l border-slate-800/80 transition-colors"
                    >
                      <ChevronDown className="h-2.5 w-2.5" />
                    </button>
                  </div>

                  {openMenuKind === 'copy' && (
                    <div
                      className={`absolute bottom-full mb-1 z-30 w-48 rounded-lg bg-slate-950 border border-slate-800 shadow-xl py-1 text-[11px] ${
                        m.role === 'user' ? 'right-0' : 'left-0'
                      }`}
                    >
                      <button
                        onClick={() => act().copyMessageRef(m.id, 'text', m.content)}
                        className="w-full flex items-center gap-2 px-2.5 py-1.5 text-left text-slate-200 hover:bg-slate-800/90"
                      >
                        <Copy className="h-3 w-3 text-slate-400 shrink-0" />
                        <div>
                          <div className="font-medium">Copy Message</div>
                          <div className="text-[10px] text-slate-500">Raw message text</div>
                        </div>
                      </button>
                      <button
                        onClick={() => act().copyMessageRef(m.id, 'message')}
                        className="w-full flex items-center gap-2 px-2.5 py-1.5 text-left text-slate-200 hover:bg-slate-800/90"
                      >
                        <Link2 className="h-3 w-3 text-cyan-400 shrink-0" />
                        <div>
                          <div className="font-medium">Copy Ref</div>
                          <div className="text-[10px] text-slate-500">@ref to this message only</div>
                        </div>
                      </button>
                      <button
                        onClick={() => act().copyMessageRef(m.id, 'context')}
                        className="w-full flex items-center gap-2 px-2.5 py-1.5 text-left text-slate-200 hover:bg-slate-800/90"
                      >
                        <Layers className="h-3 w-3 text-cyan-400 shrink-0" />
                        <div>
                          <div className="font-medium">Copy Ref + Context</div>
                          <div className="text-[10px] text-slate-500">@ref + thread brief</div>
                        </div>
                      </button>
                    </div>
                  )}
                </div>

                {/* Split Fork button: default forks into same harness; dropdown forks into any harness */}
                <div className="relative inline-flex" data-msg-menu-root="true">
                  <div className="inline-flex items-stretch rounded-md bg-slate-900/80 border border-slate-800/80 overflow-hidden">
                    <button
                      disabled={forkingAny}
                      onClick={() => act().fork(m.id)}
                      title={`Fork conversation from this message (in ${shortHarnessLabel(harnessId)})`}
                      className="inline-flex items-center gap-1 px-2 py-0.5 text-[10px] text-slate-400 hover:bg-slate-800 hover:text-cyan-300 transition-colors disabled:opacity-50"
                    >
                      {forkingThis ? (
                        <Loader2 className="h-2.5 w-2.5 animate-spin text-cyan-400" />
                      ) : (
                        <GitFork className="h-2.5 w-2.5" />
                      )}
                      {forkingThis ? 'Forking...' : 'Fork'}
                    </button>
                    <button
                      disabled={forkingAny}
                      onClick={() => act().toggleMenu(m.id, 'fork')}
                      title="Fork from this message into another harness"
                      aria-label="Fork into another harness"
                      className="inline-flex items-center px-1 py-0.5 text-slate-400 hover:bg-slate-800 hover:text-cyan-300 border-l border-slate-800/80 transition-colors disabled:opacity-50"
                    >
                      <ChevronDown className="h-2.5 w-2.5" />
                    </button>
                  </div>

                  {openMenuKind === 'fork' && (
                    <div
                      className={`absolute bottom-full mb-1 z-30 w-44 rounded-lg bg-slate-950 border border-slate-800 shadow-xl py-1 text-[11px] ${
                        m.role === 'user' ? 'right-0' : 'left-0'
                      }`}
                    >
                      <div className="px-2.5 py-1 text-[10px] uppercase tracking-wider text-slate-500">
                        Fork to Harness
                      </div>
                      {harnessIds.map((hid) => (
                        <button
                          key={hid}
                          onClick={() => act().fork(m.id, hid)}
                          className="w-full flex items-center justify-between gap-2 px-2.5 py-1.5 text-left text-slate-200 hover:bg-slate-800/90"
                        >
                          <span className="inline-flex items-center gap-1.5">
                            <GitFork className="h-3 w-3 text-cyan-400" />
                            <span className="capitalize">{shortHarnessLabel(hid)}</span>
                          </span>
                          {hid === harnessId && (
                            <span className="text-[9px] text-slate-500">current</span>
                          )}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            )}
          </div>
        ) : m.status === 'streaming' && m.queued ? (
          <div
            data-queued-reply
            className="inline-flex items-center gap-2 rounded-xl border border-dashed border-slate-700 px-3.5 py-2 text-xs text-slate-400"
          >
            <Hourglass className="h-3.5 w-3.5 text-slate-500" />
            Queued: the agent picks this up after its current turn
          </div>
        ) : null}

        {m.role === 'assistant' && m.status === 'streaming' && !m.queued && (
          <WorkingIndicator since={m.created_at} waiting={cards?.some((c) => !c.decision) ?? false} />
        )}

        {m.error && (
          <div className="flex flex-wrap items-center gap-2 rounded-lg bg-rose-500/10 border border-rose-500/30 px-3 py-2 text-xs text-rose-200">
            <span className="min-w-0 flex-1 break-words">{m.error}</span>
            {isLast && !terminalBlocked && (
              <button
                type="button"
                onClick={() => void act().openTerminalView()}
                className="shrink-0 inline-flex items-center gap-1 rounded-md border border-rose-400/40 px-2 py-0.5 text-rose-100 hover:bg-rose-500/20"
              >
                <Terminal className="h-3 w-3" />
                Continue in terminal
              </button>
            )}
          </div>
        )}
        {m.status === 'cancelled' && (
          <div className="text-[11px] text-amber-400">Turn cancelled.</div>
        )}
      </div>

    </div>
  )
})

export const ChatView = memo(function ChatView(props: ChatViewProps) {
  const { threads } = props
  const [known, setKnown] = useState<Set<string> | null>(null)
  useEffect(() => {
    if (threads.length > 0) setKnown(new Set(threads.map((t) => t.id)))
  }, [threads])
  return (
    <ChatSplitLayout
      activeThreadId={props.activeThreadId}
      knownThreadIds={known}
      onSelectThread={props.onSelectThread}
      renderSingle={(controls) => <ChatPanel {...props} mode="full" paneControls={controls} />}
      renderList={() => <ChatPanel {...props} mode="list" />}
      renderPane={(pane) => (
        <ChatPanel
          key={pane.key}
          {...props}
          mode="pane"
          activeThreadId={pane.threadId}
          onSelectThread={pane.selectThread}
          paneControls={pane.controls}
        />
      )}
    />
  )
})

const ChatPanel = memo(function ChatPanel({
  harnesses,
  threads,
  activeThreadId,
  showThreadList,
  onShowThreadList,
  onSelectThread,
  onRefreshThreads,
  onAttachTerminalSession,
  mode = 'full',
  paneControls,
}: ChatPanelProps) {
  // Several panels can be on screen at once: element ids must be unique per panel.
  const uid = useId()
  const [filterHarness, setFilterHarness] = useState<string>('all')
  const [showNewForm, setShowNewForm] = useState(false)
  // Below lg the thread list and the conversation each take the full page; this picks which.
  const showMobileList = showThreadList || !activeThreadId
  const [listCollapsed, setListCollapsed] = useState(readListCollapsed)

  // Only installed harnesses are offered (existing threads of others stay under All).
  const harnessIdsKey = harnesses.filter((h) => h.installed).map((h) => h.id).join(',')
  const harnessIds = useMemo(() => (harnessIdsKey ? harnessIdsKey.split(',') : []), [harnessIdsKey])
  const [pickedHarness, setNewHarness] = useState<string>('claude')
  const newHarness = harnessIds.includes(pickedHarness) ? pickedHarness : (harnessIds[0] ?? '')
  // Prefilled from the backend's default working directory (AOD_DEFAULT_CWD, else home).
  const [newWorkspace, setNewWorkspace] = useState<string>('')
  const [newSkipPermissions, setNewSkipPermissions] = useState(false)
  useEffect(() => {
    let cancelled = false
    api
      .health()
      .then((h) => {
        if (!cancelled && h.default_cwd) setNewWorkspace((cur) => cur || h.default_cwd || '')
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [])
  const [newModel, setNewModel] = useState<string>('')
  const [creating, setCreating] = useState(false)
  const [engines, setEngines] = useState<Record<string, EngineCapabilities>>({})
  const [permCards, setPermCards] = useState<Record<string, PermissionCardState[]>>({})
  const [showResumePicker, setShowResumePicker] = useState(false)
  const [switchingEngine, setSwitchingEngine] = useState(false)
  const [handoffMode, setHandoffMode] = useState<'shared' | 'owned' | null>(null)
  /** tmux session shown in place of the transcript (the thread's terminal view), or null for chat. */
  const [terminalView, setTerminalView] = useState<string | null>(null)

  const [thread, setThread] = useState<ChatThread | null>(null)
  const [agentMsgTick, setAgentMsgTick] = useState(0)
  const [mobileActionsOpen, setMobileActionsOpen] = useState(false)
  const [mobileInfoOpen, setMobileInfoOpen] = useState(false)
  const mobileActionsRef = useRef<HTMLDivElement>(null)
  const [composerOptionsOpen, setComposerOptionsOpen] = useState(false)
  useEffect(() => {
    setMobileActionsOpen(false)
    setMobileInfoOpen(false)
  }, [activeThreadId])

  useEffect(() => {
    if (!mobileActionsOpen) return
    const dismissOutside = (event: PointerEvent) => {
      if (!mobileActionsRef.current?.contains(event.target as Node)) setMobileActionsOpen(false)
    }
    const dismissOnEscape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || mobileActionsRef.current?.querySelector('[role="dialog"]')) return
      event.preventDefault()
      setMobileActionsOpen(false)
      mobileActionsRef.current?.querySelector<HTMLButtonElement>('button[aria-controls]')?.focus()
    }
    document.addEventListener('pointerdown', dismissOutside)
    document.addEventListener('keydown', dismissOnEscape)
    return () => {
      document.removeEventListener('pointerdown', dismissOutside)
      document.removeEventListener('keydown', dismissOnEscape)
    }
  }, [mobileActionsOpen])
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const activeThreadIdRef = useRef(activeThreadId)
  activeThreadIdRef.current = activeThreadId
  const [prompt, setPromptState] = useState(() => readChatDraft(activeThreadId))
  const setPrompt = useCallback((next: string) => {
    setPromptState(next)
    writeChatDraft(activeThreadIdRef.current, next)
  }, [])
  useEffect(() => {
    setPromptState(readChatDraft(activeThreadId))
    setMention(null)
  }, [activeThreadId])
  const dictation = useDictation()
  const dictating = dictation.state !== 'idle'
  const cancelDictation = dictation.cancel
  useEffect(() => cancelDictation, [activeThreadId, cancelDictation])
  useEffect(() => {
    if (dictation.error) setError(dictation.error)
  }, [dictation.error])
  const speech = useSpeech()
  const warmedSpeech = useRef(false)
  useEffect(() => {
    if (speech.error) setError(speech.error)
  }, [speech.error])
  const stopSpeech = speech.stop
  useEffect(() => stopSpeech, [activeThreadId, stopSpeech])
  const [running, setRunning] = useState(false)
  const [wsReady, setWsReady] = useState(false)
  const [error, setError] = useState<string | null>(null)
  /** A dialog the hosted agent TUI shows (trust/permission prompt): its screen text, or null. */
  const [terminalDialog, setTerminalDialog] = useState<string | null>(null)
  const [droppingTerminal, setDroppingTerminal] = useState(false)
  const [syncing, setSyncing] = useState(false)
  const [attachedContextIds, setAttachedContextIds] = useState<string[]>([])
  // Images to send with the next message: uploaded as soon as they are added.
  const [pendingImages, setPendingImages] = useState<PendingImage[]>([])
  const pendingImagesRef = useRef(pendingImages)
  pendingImagesRef.current = pendingImages
  const imageInputRef = useRef<HTMLInputElement>(null)
  const [draggingImages, setDraggingImages] = useState(false)
  useEffect(() => () => pendingImagesRef.current.forEach((p) => URL.revokeObjectURL(p.preview)), [])
  // "@" mention picker: open while the caret sits right after an "@word" token in the composer.
  const [mention, setMention] = useState<{ start: number; query: string } | null>(null)
  const [mentionIndex, setMentionIndex] = useState(0)
  const composerRef = useRef<HTMLTextAreaElement>(null)
  const syncComposerHeight = useCallback(() => {
    const el = composerRef.current
    if (!el) return
    el.style.height = 'auto'
    const cs = window.getComputedStyle(el)
    const lineHeight = parseFloat(cs.lineHeight) || parseFloat(cs.fontSize) * 1.4 || 22
    const padY = (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0)
    const borderY = (parseFloat(cs.borderTopWidth) || 0) + (parseFloat(cs.borderBottomWidth) || 0)
    const maxHeight = Math.ceil(lineHeight * 8 + padY + borderY)
    const next = Math.min(el.scrollHeight, maxHeight)
    el.style.height = `${next}px`
    el.style.overflowY = el.scrollHeight > maxHeight ? 'auto' : 'hidden'
  }, [])
  useLayoutEffect(() => {
    syncComposerHeight()
  }, [prompt, activeThreadId, syncComposerHeight])
  const [copiedAction, setCopiedAction] = useState<string | null>(null)
  const [openMenu, setOpenMenu] = useState<{ msgId: string; kind: 'copy' | 'fork' } | null>(null)
  const [forkingMsgId, setForkingMsgId] = useState<string | null>(null)

  // Archive, inline rename, and live model/effort catalog state
  const [showArchived, setShowArchived] = useState(false)
  const [revealedThreadId, setRevealedThreadId] = useState<string | null>(null)
  const threadSwipe = useRef<{
    pointerId: number
    x: number
    y: number
    width: number
    initialReveal: number
    horizontal: boolean
  } | null>(null)
  const suppressThreadClick = useRef(false)
  const [renamingThreadId, setRenamingThreadId] = useState<string | null>(null)
  const [renameDraft, setRenameDraft] = useState('')
  const [renamingHeader, setRenamingHeader] = useState(false)
  const [headerRenameDraft, setHeaderRenameDraft] = useState('')
  const [modelCatalog, setModelCatalog] = useState<Record<string, ChatModelOption[]>>({})
  const [customModelMode, setCustomModelMode] = useState(false)
  const [customModelDraft, setCustomModelDraft] = useState('')

  useEffect(() => {
    api
      .chatModels()
      .then((res) => setModelCatalog(res.models ?? {}))
      .catch(() => {})
    api
      .chatEngines()
      .then((res) => setEngines(res.engines ?? {}))
      .catch(() => {})
  }, [])

  useEffect(() => {
    setHandoffMode(activeThreadId ? terminalHandoffs.get(activeThreadId) ?? null : null)
    setTerminalView(activeThreadId ? terminalViews.get(activeThreadId) ?? null : null)
  }, [activeThreadId])

  const setCollapsed = (value: boolean) => {
    setListCollapsed(value)
    writeListCollapsed(value)
  }

  useEffect(() => {
    setRenamingHeader(false)
    setCustomModelMode(false)
  }, [activeThreadId])

  useEffect(() => {
    if (!openMenu) return
    const onDocDown = (e: MouseEvent) => {
      const target = e.target as HTMLElement | null
      if (target?.closest('[data-msg-menu-root="true"]')) return
      setOpenMenu(null)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpenMenu(null)
    }
    document.addEventListener('mousedown', onDocDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDocDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [openMenu])

  const copyMessageRef = (msgId: string, mode: 'message' | 'context' | 'text', rawText?: string) => {
    if (!activeThreadId) return
    const payload =
      mode === 'text'
        ? rawText || ''
        : `@ref(thread=${activeThreadId}, msg=${msgId}, mode=${mode})`
    navigator.clipboard.writeText(payload)
    const key = `${msgId}:${mode}`
    setCopiedAction(key)
    setOpenMenu(null)
    window.setTimeout(() => setCopiedAction((cur) => (cur === key ? null : cur)), 1600)
  }

  const handleForkFromMessage = async (msgId: string, targetHarness?: string) => {
    if (!activeThreadId || forkingMsgId) return
    setForkingMsgId(msgId)
    setOpenMenu(null)
    setError(null)
    try {
      const res = await api.forkChatThread(activeThreadId, {
        message_id: msgId,
        harness_id: targetHarness,
      })
      await onRefreshThreads()
      onSelectThread(res.thread.id)
    } catch (err) {
      setError(errorText(err))
    } finally {
      setForkingMsgId(null)
    }
  }

  const pastedRefCount = (prompt.match(/@ref\(\s*thread=[a-zA-Z0-9_-]+\s*,\s*msg=[a-zA-Z0-9_-]+(?:\s*,\s*mode=(?:message|context))?\s*\)/g) ?? []).length

  const wsRef = useRef<WebSocket | null>(null)
  const transcriptRef = useRef<HTMLDivElement>(null)
  const transcriptContentRef = useRef<HTMLDivElement>(null)
  const followTranscript = useRef(true)
  // After a thread opens, keep it pinned to the bottom while late content (Markdown, code,
  // diagrams, images) lays out, until this time or until the user scrolls themselves.
  const pinTranscriptUntil = useRef(0)
  const pinTranscript = () => {
    pinTranscriptUntil.current = performance.now() + 2500
  }
  const transcriptScrollTarget = useRef<number | null>(null)
  const transcriptIdleTimer = useRef<number | null>(null)
  /** A running jump animation: its frame, destination, and the last scrollTop it set. */
  const transcriptAnim = useRef<{ frame: number; target: number; last: number } | null>(null)
  const [showTranscriptJumps, setShowTranscriptJumps] = useState(false)
  const [transcriptPosition, setTranscriptPosition] = useState({
    hasEarlier: false,
    hasLater: false,
    hasPrevMine: false,
    hasNextMine: false,
  })
  /** Scroll positions that put each of the user's own messages at the top of the transcript. */
  const myMessageStops = (transcript: HTMLDivElement): number[] => {
    const box = transcript.getBoundingClientRect()
    return Array.from(transcript.querySelectorAll<HTMLElement>('[data-msg-role="user"]')).map((el) =>
      Math.max(0, el.getBoundingClientRect().top - box.top + transcript.scrollTop - MY_MESSAGE_MARGIN),
    )
  }
  /** Where the previous / next of the user's messages is (null: none in that direction). */
  const myMessageTargets = (transcript: HTMLDivElement, from: number = transcript.scrollTop) => {
    const top = from
    const max = transcript.scrollHeight - transcript.clientHeight
    const stops = myMessageStops(transcript)
    const prev = stops.filter((y) => y < top - 2).pop() ?? null
    const mine = stops.find((y) => y > top + 2)
    // Past the user's last message, "next" is the end of the transcript.
    const next = top < max - 1 ? Math.min(mine ?? max, max) : null
    return { prev, next, nextIsEnd: next !== null && (mine === undefined || mine >= max) }
  }
  const updateTranscriptPosition = () => {
    const transcript = transcriptRef.current
    if (!transcript) return
    const remaining = transcript.scrollHeight - transcript.clientHeight - transcript.scrollTop
    const hasEarlier = transcript.scrollTop > 1 || hiddenCountRef.current > 0
    const hasLater = remaining > 1
    const mine = myMessageTargets(transcript)
    const hasPrevMine = mine.prev !== null || hiddenCountRef.current > 0
    const hasNextMine = mine.next !== null
    setTranscriptPosition((previous) =>
      previous.hasEarlier === hasEarlier &&
      previous.hasLater === hasLater &&
      previous.hasPrevMine === hasPrevMine &&
      previous.hasNextMine === hasNextMine
        ? previous
        : { hasEarlier, hasLater, hasPrevMine, hasNextMine },
    )
  }
  /** Keep the jump buttons up (they're being used); hide them after `ms` of no use. */
  const jumpsHovered = useRef(false)
  const holdTranscriptJumps = (ms: number | null) => {
    if (transcriptIdleTimer.current !== null) window.clearTimeout(transcriptIdleTimer.current)
    const hold = jumpsHovered.current ? null : ms // never hide under a mouse pointer
    transcriptIdleTimer.current = hold === null ? null : window.setTimeout(hideTranscriptJumps, hold)
    setShowTranscriptJumps(true)
  }
  /** Step to the user's previous / next message. The buttons stay up for repeated taps. */
  const jumpMyMessage = (dir: 'prev' | 'next') => {
    const transcript = transcriptRef.current
    if (!transcript) return
    // Repeated taps step on from where the running jump is heading, not from mid-flight.
    const from = transcriptAnim.current?.target ?? transcript.scrollTop
    const targets = myMessageTargets(transcript, from)
    if (dir === 'next' && targets.nextIsEnd) {
      jumpTranscript('bottom', true) // the same as the end button: follows new output from there
      return
    }
    const target = targets[dir]
    holdTranscriptJumps(MY_MESSAGE_HOLD_MS)
    if (target === null && dir === 'prev' && hiddenCountRef.current > 0) {
      showEarlier(false, 'prev') // render earlier messages, then step again
      return
    }
    if (target === null) return
    followTranscript.current = transcript.scrollHeight - transcript.clientHeight - target <= 24
    animateTranscriptTo(() => target)
  }
  const hideTranscriptJumps = () => {
    jumpsHovered.current = false
    if (transcriptIdleTimer.current !== null) window.clearTimeout(transcriptIdleTimer.current)
    transcriptIdleTimer.current = null
    setShowTranscriptJumps(false)
  }
  // ---- Diagnostics: the chat jumping to the top on phones (not reproduced in emulation).
  // A short trail of what happened recently; when the scroll position drops from far down to
  // the very top, the trail is sent to <data_dir>/client-debug.log.
  const scrollTrail = useRef<string[]>([])
  // ---- Windowing: long threads render only their latest messages at first. `hiddenStart` is
  // how many messages at the start are not rendered (fixed once the thread has loaded, so new
  // messages never push rendered ones out). Earlier ones load as you scroll up.
  const [hiddenStart, setHiddenStart] = useState<number | null>(null)
  const windowStart = hiddenStart ?? Math.max(0, messages.length - TRANSCRIPT_WINDOW)
  const hiddenCountRef = useRef(0)
  hiddenCountRef.current = windowStart
  const prependScroll = useRef<{ height: number; top: number; then?: 'top' | 'prev' } | null>(null)
  const showEarlier = (all = false, then?: 'top' | 'prev') => {
    const tr = transcriptRef.current
    if (!tr || hiddenCountRef.current === 0) return
    prependScroll.current = { height: tr.scrollHeight, top: tr.scrollTop, then }
    setHiddenStart(all ? 0 : Math.max(0, hiddenCountRef.current - TRANSCRIPT_WINDOW))
  }
  const syncScrollRestore = useRef<{ top: number; follow: boolean } | null>(null)
  const lastTranscriptTop = useRef(0)
  const lastUserScrollInput = useRef(0)
  const lastTopReport = useRef(0)
  const trail = (what: string) => {
    const t = scrollTrail.current
    t.push(`${Math.round(performance.now())} ${what}`)
    if (t.length > 80) t.shift()
    ;(window as unknown as { __aodScrollTrail?: string[] }).__aodScrollTrail = t
  }
  const checkTopJump = (where: string) => {
    const tr = transcriptRef.current
    if (!tr) return
    const top = tr.scrollTop
    const prev = lastTranscriptTop.current
    if (tr.clientHeight > 0) lastTranscriptTop.current = top
    if (top > 4 || prev < 1500 || tr.clientHeight === 0) return
    trail(`TOP-JUMP via ${where}: ${Math.round(prev)} -> ${Math.round(top)}`)
    // The user's own scrolling (wheel, touch, keys, jump buttons) is not a bug.
    if (performance.now() - lastUserScrollInput.current < 1500) return
    if (performance.now() - lastTopReport.current < 15000) return
    lastTopReport.current = performance.now()
    void fetch('/api/debug/client-log', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        kind: 'chat-scroll-top',
        where,
        thread: activeThreadId,
        since_user_input_ms: Math.round(performance.now() - lastUserScrollInput.current),
        follow: followTranscript.current,
        pinned_ms_left: Math.round(pinTranscriptUntil.current - performance.now()),
        transcript: { scrollHeight: tr.scrollHeight, clientHeight: tr.clientHeight },
        viewport: { w: window.innerWidth, h: window.innerHeight, vv: window.visualViewport?.height },
        visibility: document.visibilityState,
        ua: navigator.userAgent,
        trail: scrollTrail.current,
      }),
    }).catch(() => {})
  }

  const handleTranscriptScroll = () => {
    const transcript = transcriptRef.current
    if (!transcript) return
    checkTopJump('scroll')
    updateTranscriptPosition()
    // During a glide every scroll event is ours or leftover momentum; a new touch or press
    // (see the effect below) is what hands the scroll back to the user.
    if (transcriptAnim.current !== null) return
    // Scrolls while a freshly opened thread settles are layout (content swapped or grown), not the user.
    if (performance.now() < pinTranscriptUntil.current) return
    if (
      transcriptScrollTarget.current !== null &&
      Math.abs(transcript.scrollTop - transcriptScrollTarget.current) <= 1
    ) return

    transcriptScrollTarget.current = null
    followTranscript.current = transcript.scrollHeight - transcript.clientHeight - transcript.scrollTop <= 24
    if (transcriptIdleTimer.current !== null) window.clearTimeout(transcriptIdleTimer.current)
    setShowTranscriptJumps(true)
    transcriptIdleTimer.current = window.setTimeout(hideTranscriptJumps, 850)
  }
  const jumpTranscript = (edge: 'top' | 'bottom', interruptMomentum = false) => {
    trail(`jump ${edge}${interruptMomentum ? ' (button)' : ''}`)
    if (interruptMomentum) lastUserScrollInput.current = performance.now() // a jump button
    if (edge === 'top' && interruptMomentum && hiddenCountRef.current > 0) {
      showEarlier(true, 'top') // the very top: render the whole thread first
      return
    }
    const transcript = transcriptRef.current
    if (!transcript) return
    followTranscript.current = edge === 'bottom'
    const align = () => {
      const target = edge === 'top' ? 0 : Math.max(0, transcript.scrollHeight - transcript.clientHeight)
      transcriptScrollTarget.current = target
      transcript.scrollTop = target
    }
    if (!interruptMomentum) {
      if (transcriptAnim.current === null) align() // a running glide already tracks its target
      return
    }

    hideTranscriptJumps()
    transcript.focus({ preventScroll: true })
    // Re-read the bottom every frame: streamed content may grow while we glide there.
    animateTranscriptTo(() => (edge === 'top' ? 0 : Math.max(0, transcript.scrollHeight - transcript.clientHeight)))
  }
  const stopTranscriptAnimation = () => {
    const anim = transcriptAnim.current
    if (anim === null) return
    window.cancelAnimationFrame(anim.frame)
    transcriptAnim.current = null
    transcriptRef.current?.style.removeProperty('overflow-y')
  }
  /**
   * Glide the transcript to a position (ease-out). Native scrolling is frozen (overflow hidden)
   * for the whole glide, which ends any momentum and keeps leftover inertia from fighting it.
   */
  const animateTranscriptTo = (getTarget: () => number) => {
    const transcript = transcriptRef.current
    if (!transcript) return
    stopTranscriptAnimation()
    transcript.style.overflowY = 'hidden'
    const from = transcript.scrollTop
    const firstTarget = getTarget()
    const duration = Math.min(450, 200 + Math.abs(firstTarget - from) * 0.05)
    const start = performance.now()
    const step = (now: number) => {
      const anim = transcriptAnim.current
      if (anim === null) return
      const p = Math.min(1, (now - start) / duration)
      const eased = 1 - Math.pow(1 - p, 3)
      const target = getTarget()
      anim.target = target
      transcript.scrollTop = Math.round(from + (target - from) * eased)
      anim.last = transcript.scrollTop
      transcriptScrollTarget.current = anim.last
      if (p < 1) {
        anim.frame = window.requestAnimationFrame(step)
      } else {
        transcriptAnim.current = null
        transcript.style.removeProperty('overflow-y')
        updateTranscriptPosition()
      }
    }
    transcriptAnim.current = { frame: window.requestAnimationFrame(step), target: firstTarget, last: from }
  }

  useEffect(() => {
    const transcript = transcriptRef.current
    const content = transcriptContentRef.current
    if (!transcript || !content) return
    let wasHidden = transcript.clientHeight === 0
    const observer = new ResizeObserver(() => {
      // A conversation that was hidden (phone list view, collapsed pane) and is now shown
      // opens at its latest message, like a freshly opened thread.
      const hidden = transcript.clientHeight === 0
      trail(`resize ch=${transcript.clientHeight} sh=${transcript.scrollHeight} top=${Math.round(transcript.scrollTop)}`)
      checkTopJump('resize')
      if (wasHidden && !hidden && followTranscript.current) pinTranscript()
      wasHidden = hidden
      if (!hidden && performance.now() < pinTranscriptUntil.current && followTranscript.current) jumpTranscript('bottom')
      updateTranscriptPosition()
    })
    observer.observe(transcript)
    observer.observe(content)
    // A new touch or press on the transcript takes over from a running glide.
    const grab = () => {
      pinTranscriptUntil.current = 0
      stopTranscriptAnimation()
    }
    // Any scrolling input from the user ends the open-thread pin.
    const unpin = () => {
      pinTranscriptUntil.current = 0
      lastUserScrollInput.current = performance.now()
    }
    const onTouch = () => {
      lastUserScrollInput.current = performance.now()
      trail('touch')
    }
    const onVisibility = () => trail(`visibility ${document.visibilityState}`)
    transcript.addEventListener('touchstart', onTouch, { passive: true })
    document.addEventListener('visibilitychange', onVisibility)
    transcript.addEventListener('pointerdown', grab, { passive: true })
    transcript.addEventListener('touchstart', grab, { passive: true })
    transcript.addEventListener('wheel', unpin, { passive: true })
    transcript.addEventListener('keydown', unpin)
    return () => {
      observer.disconnect()
      transcript.removeEventListener('pointerdown', grab)
      transcript.removeEventListener('touchstart', grab)
      transcript.removeEventListener('wheel', unpin)
      transcript.removeEventListener('touchstart', onTouch)
      document.removeEventListener('visibilitychange', onVisibility)
      transcript.removeEventListener('keydown', unpin)
      if (transcriptIdleTimer.current !== null) window.clearTimeout(transcriptIdleTimer.current)
      if (transcriptAnim.current !== null) {
        window.cancelAnimationFrame(transcriptAnim.current.frame)
        transcriptAnim.current = null
        transcript.style.removeProperty('overflow-y')
      }
    }
  }, [])

  const threadCacheRef = useRef<Map<string, ChatThread>>(new Map())
  const threadsRef = useRef(threads)
  threadsRef.current = threads
  const refreshThreadsRef = useRef(onRefreshThreads)
  refreshThreadsRef.current = onRefreshThreads
  const [loadingThread, setLoadingThread] = useState(false)

  // Keep local thread cache updated as streaming messages arrive
  useEffect(() => {
    if (thread && activeThreadId === thread.id) {
      threadCacheRef.current.set(thread.id, { ...thread, messages })
    }
  }, [thread, messages, activeThreadId])

  useEffect(() => {
    trail(`thread effect ${activeThreadId ?? 'none'} mode=${mode} cached=${activeThreadId ? threadCacheRef.current.has(activeThreadId) : '-'}`)
    followTranscript.current = true
    pinTranscript()
    setHiddenStart(null)
    lastTranscriptTop.current = 0 // a new thread starts at its own top: not a jump
    if (mode === 'list') return // the list beside split panes shows no conversation
    hideTranscriptJumps()
    if (!activeThreadId) {
      setThread(null)
      setMessages([])
      setRunning(false)
      setWsReady(false)
      setLoadingThread(false)
      return
    }

    let cancelled = false
    const controller = new AbortController()
    setError(null)
    setOpenMenu(null)
    setPermCards({})
    setTerminalDialog(null)

    // Immediately switch header & cached messages (0 ms perceived latency)
    const cached = threadCacheRef.current.get(activeThreadId)
    if (cached) {
      setThread(cached)
      setMessages(cached.messages ?? [])
      setRunning(cached.status === 'running')
      setLoadingThread(false)
    } else {
      const meta = threadsRef.current.find((t) => t.id === activeThreadId) ?? null
      setThread(meta)
      setMessages([])
      setRunning(meta?.status === 'running')
      setLoadingThread(true)
    }

    // The WebSocket `sync` frame is the authoritative snapshot (taken atomically with the
    // stream subscription). The HTTP fetch is only a first-paint fallback: once a `sync`
    // has landed, a late HTTP response would be older and wipe deltas applied since.
    let gotSync = false

    api
      .getChatThread(activeThreadId, controller.signal)
      .then((res) => {
        if (cancelled || gotSync) return
        threadCacheRef.current.set(activeThreadId, res.thread)
        setThread(res.thread)
        setMessages((prev) => reuseUnchanged(prev, res.thread.messages ?? []))
        setRunning(res.thread.status === 'running')
        setLoadingThread(false)
        if (followTranscript.current) pinTranscript()
        requestAnimationFrame(() => {
          if (!cancelled && followTranscript.current) jumpTranscript('bottom')
        })
      })
      .catch((err) => {
        if (cancelled || gotSync || (err instanceof DOMException && err.name === 'AbortError')) return
        setLoadingThread(false)
        setError(errorText(err))
      })

    let socket: WebSocket | null = null
    let retryTimer: number | undefined
    let retryDelay = 500

    // Turns run server-side regardless of this socket, so if it drops (laptop sleep,
    // Tailscale blip, backend reload) reconnect and let the fresh `sync` frame catch us up.
    const connect = () => {
      const sock = new WebSocket(wsUrl(`/ws/chat/${encodeURIComponent(activeThreadId)}`))
      socket = sock
      wsRef.current = sock
      sock.onopen = () => {
        trail('ws open')
        if (cancelled) return
        retryDelay = 500
        setWsReady(true)
      }
      sock.onclose = () => {
        trail('ws close')
        if (cancelled || socket !== sock) return
        setWsReady(false)
        retryTimer = window.setTimeout(connect, retryDelay)
        retryDelay = Math.min(retryDelay * 2, 5000)
      }
      sock.onmessage = handleFrame
    }

    const handleFrame = (evt: MessageEvent) => {
      if (cancelled) return
      try {
        const data = JSON.parse(String(evt.data))
        if (data.type === 'sync') {
          trail(`ws sync (${(data.thread.messages ?? []).length} msgs)`)
          const firstSync = !gotSync
          // A later snapshot replaces every message: keep the reader's place (Safari has no
          // scroll anchoring and drops to the top when the content is swapped).
          const tr = transcriptRef.current
          if (!firstSync && tr && tr.clientHeight > 0) {
            syncScrollRestore.current = { top: tr.scrollTop, follow: followTranscript.current }
          }
          gotSync = true
          threadCacheRef.current.set(activeThreadId, data.thread)
          setThread(data.thread)
          setMessages((prev) => reuseUnchanged(prev, data.thread.messages ?? []))
          setRunning(data.thread.status === 'running')
          setLoadingThread(false)
          setPermCards((prev) =>
            permissionsFromSnapshot(prev, data.thread.messages ?? [], data.thread.pending_permissions),
          )
          const dialog = (data.thread as ThreadWithDialog).awaiting_terminal
          setTerminalDialog(dialog?.active ? dialog.summary || '' : null)
          if (firstSync) {
            if (followTranscript.current) pinTranscript()
            requestAnimationFrame(() => {
              if (!cancelled && followTranscript.current) jumpTranscript('bottom')
            })
          }
        } else if (data.type === 'awaiting_terminal') {
          setTerminalDialog(data.active ? String(data.summary ?? '') : null)
        } else if (data.type === 'agent_message') {
          setAgentMsgTick((n) => n + 1)
        } else if (data.type === 'turn_started') {
          setRunning(true)
          // A chat send reclaims an owned session from the terminal.
          if (terminalHandoffs.get(activeThreadId) === 'owned') {
            terminalHandoffs.delete(activeThreadId)
            setHandoffMode(null)
          }
          setMessages((prev) => {
            if (prev.some((m) => m.id === data.assistant_message.id)) return prev
            return [...prev, data.user_message, data.assistant_message]
          })
        } else if (data.type === 'queued' || data.type === 'dequeued') {
          const queued = data.type === 'queued'
          setMessages((prev) => prev.map((m) => (m.id === data.message_id ? { ...m, queued } : m)))
        } else if (data.type === 'message_removed') {
          // Answered together with the next message: no reply of its own.
          setMessages((prev) => prev.filter((m) => m.id !== data.message_id))
        } else if (data.type === 'session_bound') {
          setThread((prev) => (prev ? { ...prev, provider_session_id: data.provider_session_id } : prev))
        } else if (data.type === 'text_delta') {
          setMessages((prev) =>
            prev.map((m) => (m.id === data.message_id ? { ...m, content: m.content + data.text, queued: false } : m)),
          )
        } else if (data.type === 'reasoning_delta') {
          setMessages((prev) =>
            prev.map((m) => (m.id === data.message_id ? { ...m, reasoning: m.reasoning + data.text } : m)),
          )
        } else if (data.type === 'tool_use') {
          setMessages((prev) =>
            prev.map((m) =>
              m.id === data.message_id ? { ...m, tool_events: [...m.tool_events, data.tool] } : m,
            ),
          )
        } else if (data.type === 'tool_result') {
          setMessages((prev) =>
            prev.map((m) =>
              m.id === data.message_id
                ? {
                    ...m,
                    tool_events: m.tool_events.map((t) =>
                      t.id === data.id
                        ? { ...t, status: data.is_error ? 'error' : 'done', output: data.output }
                        : t,
                    ),
                  }
                : m,
            ),
          )
        } else if (data.type === 'permission_request') {
          const card: PermissionCardState = {
            request_id: data.request_id,
            tool: data.tool,
            summary: data.summary ?? '',
            options: Array.isArray(data.options) && data.options.length > 0 ? data.options : ['allow_once', 'deny'],
            decision: null,
            sending: null,
          }
          setPermCards((prev) => {
            const list = prev[data.message_id] ?? []
            if (list.some((c) => c.request_id === card.request_id)) return prev
            return { ...prev, [data.message_id]: [...list, card] }
          })
        } else if (data.type === 'permission_resolved') {
          setPermCards((prev) => {
            const next: Record<string, PermissionCardState[]> = {}
            for (const [mid, cards] of Object.entries(prev)) {
              next[mid] = cards.map((c) =>
                c.request_id === data.request_id
                  ? { ...c, decision: String(data.decision ?? 'resolved'), sending: null }
                  : c,
              )
            }
            return next
          })
        } else if (data.type === 'error') {
          // An error after answering a prompt (e.g. it was already answered elsewhere) unlocks its buttons.
          setPermCards((prev) => {
            if (!Object.values(prev).some((cards) => cards.some((c) => c.sending))) return prev
            const next: Record<string, PermissionCardState[]> = {}
            for (const [mid, cards] of Object.entries(prev)) {
              next[mid] = cards.map((c) => (c.sending ? { ...c, sending: null } : c))
            }
            return next
          })
          if (data.message_id) {
            setMessages((prev) =>
              prev.map((m) =>
                m.id === data.message_id ? { ...m, status: 'error', error: data.message } : m,
              ),
            )
          } else {
            setError(data.message)
          }
        } else if (data.type === 'turn_completed') {
          // Messages sent mid-turn may still be on their way: the thread says whether it's idle.
          setRunning(data.thread ? data.thread.status === 'running' : false)
          setMessages((prev) =>
            prev.map((m) => (m.id === data.message_id ? { ...m, status: data.status, queued: false } : m)),
          )
          setPermCards((prev) => {
            const cards = prev[data.message_id]
            if (!cards || cards.every((c) => c.decision)) return prev
            return {
              ...prev,
              [data.message_id]: cards.map((c) => (c.decision ? c : { ...c, decision: 'expired', sending: null })),
            }
          })
          if (data.thread) {
            setThread((prev) => (prev ? { ...prev, ...data.thread } : data.thread))
          }
          refreshThreadsRef.current()
        }
      } catch {
        // ignore malformed frame
      }
    }

    connect()

    return () => {
      cancelled = true
      controller.abort()
      window.clearTimeout(retryTimer)
      socket?.close()
      if (wsRef.current === socket) {
        wsRef.current = null
      }
    }
  }, [activeThreadId])

  // Back from Terminal view: re-read the harness transcript so turns typed there show up.
  const pullTerminalTurns = async () => {
    if (!activeThreadId || syncing) return
    setSyncing(true)
    setError(null)
    try {
      const res = await api.syncChatThread(activeThreadId)
      setThread(res.thread)
      setMessages((prev) => reuseUnchanged(prev, res.thread.messages ?? []))
      setRunning(res.thread.status === 'running')
    } catch (err) {
      setError(errorText(err))
    } finally {
      setSyncing(false)
    }
  }

  useEffect(() => {
    if (running && followTranscript.current) jumpTranscript('bottom')
  }, [messages, running])

  // After a resync re-render: put the reader back where they were (see the sync handler).
  useLayoutEffect(() => {
    const saved = syncScrollRestore.current
    const tr = transcriptRef.current
    if (!saved || !tr) return
    syncScrollRestore.current = null
    if (saved.follow) {
      jumpTranscript('bottom')
    } else if (Math.abs(tr.scrollTop - saved.top) > 2) {
      trail(`sync restore ${Math.round(tr.scrollTop)} -> ${Math.round(saved.top)}`)
      tr.scrollTop = saved.top
      transcriptScrollTarget.current = tr.scrollTop
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [messages])

  // Fix the window once the thread has loaded (later messages are appended to it).
  useEffect(() => {
    if (hiddenStart === null && messages.length > 0 && !loadingThread) {
      setHiddenStart(Math.max(0, messages.length - TRANSCRIPT_WINDOW))
    }
  }, [hiddenStart, messages.length, loadingThread])

  // Earlier messages were rendered above: keep the same content in view, then finish the
  // navigation that asked for them.
  useLayoutEffect(() => {
    const pending = prependScroll.current
    const tr = transcriptRef.current
    if (!pending || !tr) return
    prependScroll.current = null
    tr.scrollTop = pending.top + (tr.scrollHeight - pending.height)
    transcriptScrollTarget.current = tr.scrollTop
    trail(`showed earlier: hidden ${windowStart}`)
    if (pending.then === 'top') jumpTranscript('top', true)
    else if (pending.then === 'prev') jumpMyMessage('prev')
    else updateTranscriptPosition()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [windowStart])

  // Scrolling near the top of what is rendered loads the next earlier batch.
  const earlierSentinel = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const el = earlierSentinel.current
    const root = transcriptRef.current
    if (!el || !root || windowStart === 0) return
    const io = new IntersectionObserver(
      (entries) => {
        if (!entries.some((e) => e.isIntersecting)) return
        if (performance.now() < pinTranscriptUntil.current) return // still settling at the bottom
        if (prependScroll.current) return
        showEarlier()
      },
      { root, rootMargin: '800px 0px 0px 0px' },
    )
    io.observe(el)
    return () => io.disconnect()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [windowStart, messages.length > 0])

  useEffect(() => {
    trail(`messages ${messages.length}${loadingThread ? ' (loading)' : ''}`)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [messages.length, loadingThread])

  useEffect(() => {
    trail('ChatView mount')
    return () => trail('ChatView unmount')
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const handleCreateThread = async () => {
    setCreating(true)
    setError(null)
    try {
      const res = await api.createChatThread({
        harness_id: newHarness,
        workspace_path: newWorkspace.trim() || undefined,
        model: newModel.trim() || undefined,
        permission_mode: newSkipPermissions ? 'bypass' : undefined,
        engine: 'live',
      })
      await onRefreshThreads()
      onSelectThread(res.thread.id)
      setShowNewForm(false)
    } catch (err) {
      setError(errorText(err))
    } finally {
      setCreating(false)
    }
  }

  const handleDeleteThread = async (id: string) => {
    try {
      await api.deleteChatThread(id)
      writeChatDraft(id, '')
      if (activeThreadId === id) {
        onSelectThread(null)
      }
      await onRefreshThreads()
    } catch (err) {
      setError(errorText(err))
    }
  }

  const handleToggleArchive = async (target: ChatThread) => {
    const nextArchived = !target.archived
    setError(null)
    try {
      const res = await api.updateChatThread(target.id, { archived: nextArchived })
      if (thread?.id === target.id) {
        setThread((prev) => (prev ? { ...prev, archived: res.thread.archived } : prev))
      }
      await onRefreshThreads()
      if (nextArchived && activeThreadId === target.id && !showArchived) {
        const nextActive = threads.find((t) => t.id !== target.id && !t.archived)
        onSelectThread(nextActive?.id ?? null, showThreadList)
      }
    } catch (err) {
      setError(errorText(err))
    }
  }

  const commitRename = async (id: string, nextTitle: string) => {
    const clean = nextTitle.trim()
    setRenamingThreadId(null)
    setRenamingHeader(false)
    if (!clean) return
    setError(null)
    try {
      const res = await api.updateChatThread(id, { title: clean })
      if (thread?.id === id) {
        setThread((prev) => (prev ? { ...prev, title: res.thread.title } : prev))
      }
      await onRefreshThreads()
    } catch (err) {
      setError(errorText(err))
    }
  }

  const updateActiveThreadSettings = async (patch: {
    model?: string | null
    effort?: string | null
    permission_mode?: string
  }) => {
    if (!thread) return
    setError(null)
    try {
      const res = await api.updateChatThread(thread.id, patch)
      setThread((prev) =>
        prev
          ? {
              ...prev,
              model: res.thread.model,
              effort: res.thread.effort,
              permission_mode: res.thread.permission_mode,
            }
          : prev,
      )
      await onRefreshThreads()
    } catch (err) {
      setError(errorText(err))
    }
  }

  const handleSwitchEngine = async (next: ChatEngine) => {
    if (!thread || switchingEngine) return
    setSwitchingEngine(true)
    setError(null)
    try {
      const res = await api.updateChatThread(thread.id, { engine: next })
      setThread((prev) => (prev ? { ...prev, engine: res.thread.engine ?? next } : prev))
      await onRefreshThreads()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setSwitchingEngine(false)
    }
  }

  const answerPermission = (requestId: string, decision: string) => {
    const sock = wsRef.current
    if (!sock || sock.readyState !== WebSocket.OPEN) {
      setError('Not connected to the chat stream; the prompt will reappear once it reconnects.')
      return
    }
    sock.send(JSON.stringify({ type: 'permission', request_id: requestId, decision }))
    setPermCards((prev) => {
      const next: Record<string, PermissionCardState[]> = {}
      for (const [mid, cards] of Object.entries(prev)) {
        next[mid] = cards.map((c) => (c.request_id === requestId ? { ...c, sending: decision } : c))
      }
      return next
    })
  }

  const handleResumeAdopted = async (threadId: string) => {
    await onRefreshThreads()
    onSelectThread(threadId)
  }

  const addImages = (files: File[]) => {
    const room = MAX_CHAT_IMAGES - pendingImagesRef.current.length
    if (files.length > room) setError(`At most ${MAX_CHAT_IMAGES} images per message.`)
    for (const file of files.slice(0, Math.max(0, room))) {
      const id = Math.random().toString(36).slice(2)
      const item: PendingImage = { id, preview: URL.createObjectURL(file), path: null }
      setPendingImages((prev) => [...prev, item])
      prepareImage(file)
        .then((blob) => api.uploadChatImage(blob))
        .then(({ path }) => setPendingImages((prev) => prev.map((p) => (p.id === id ? { ...p, path } : p))))
        .catch((err) => {
          removeImage(id)
          setError(`Could not attach the image: ${errorText(err)}`)
        })
    }
  }

  const removeImage = (id: string) => {
    const item = pendingImagesRef.current.find((p) => p.id === id)
    if (item) URL.revokeObjectURL(item.preview)
    setPendingImages((prev) => prev.filter((p) => p.id !== id))
  }

  const imagesUploading = pendingImages.some((p) => p.path === null)
  const canSend = wsReady && !imagesUploading && Boolean(prompt.trim() || pendingImages.length)

  const sendNow = (text: string, contextIds: string[], images: string[]) => {
    if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) return false
    followTranscript.current = true
    setError(null)
    wsRef.current.send(JSON.stringify({ type: 'send', prompt: text, context_thread_ids: contextIds, images }))
    return true
  }

  /** Send the composer. Mid-turn sends never interrupt: the harness queues them (or the
   * backend holds them until the current turn ends, for harnesses without a queue). */
  const sendPrompt = () => {
    // Sending while dictating ends the recording immediately and keeps what is already in the
    // composer. Cancelling rather than stopping is deliberate: a stop runs a final pass whose
    // text would arrive after the composer had been cleared and reappear in the next message.
    if (dictating) cancelDictation()
    const trimmed = prompt.trim()
    if (!canSend || !activeThreadId) return
    const images = pendingImages.flatMap((p) => (p.path ? [p.path] : []))
    if (!sendNow(trimmed, attachedContextIds, images)) return
    setPrompt('')
    pendingImages.forEach((p) => URL.revokeObjectURL(p.preview))
    setPendingImages([])
    setAttachedContextIds([])
    setMention(null)
  }

  /** Dictate at the caret: live text replaces itself until the final pass; never auto-sends. */
  const toggleDictation = () => {
    if (dictation.state === 'recording') {
      dictation.stop()
      return
    }
    if (dictating) {
      dictation.cancel()
      return
    }
    const el = composerRef.current
    const from = el?.selectionStart ?? prompt.length
    const before = prompt.slice(0, from)
    const after = prompt.slice(el?.selectionEnd ?? from)
    const lead = before && !/\s$/.test(before) ? ' ' : ''
    const tail = after && !/^\s/.test(after) ? ' ' : ''
    setMention(null)
    void dictation.start({
      threadId: activeThreadId,
      onText: (text) => setPrompt(text ? before + lead + text + tail + after : before + after),
      onDone: () => requestAnimationFrame(() => el?.focus()),
    })
  }

  /** Track an "@query" token ending at the caret (start of text or after whitespace). */
  const updateMention = (value: string, caret: number | null) => {
    const before = value.slice(0, caret ?? value.length)
    const m = before.match(/(^|\s)@([^\s@()]*)$/)
    if (!m) {
      setMention(null)
      return
    }
    const start = before.length - m[2].length - 1
    if (mention?.start !== start) setMentionIndex(0)
    setMention({ start, query: m[2] })
  }

  const mentionMatches = (() => {
    if (!mention) return []
    const q = mention.query.toLowerCase()
    return threads
      .filter((t) => t.id !== activeThreadId && !t.archived)
      .filter(
        (t) =>
          !q ||
          t.title.toLowerCase().includes(q) ||
          t.harness_id.toLowerCase().includes(q) ||
          t.id.toLowerCase().startsWith(q),
      )
      .slice(0, 8)
  })()

  /** Attach a thread as context and remove the "@query" text that picked it. */
  const pickMention = (tid: string) => {
    if (!mention) return
    const el = composerRef.current
    const at = mention.start
    setPrompt(prompt.slice(0, at) + prompt.slice(at + 1 + mention.query.length))
    setMention(null)
    if (tid !== activeThreadId) setAttachedContextIds((prev) => (prev.includes(tid) ? prev : [...prev, tid]))
    requestAnimationFrame(() => {
      el?.focus()
      el?.setSelectionRange(at, at)
    })
  }

  const cancelTurn = () => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ type: 'cancel' }))
    } else if (activeThreadId) {
      api.cancelChatTurn(activeThreadId).catch(() => {})
    }
  }

  /** Show the thread's own terminal in place of the chat (same session, nothing restarts). */
  const openTerminalView = async () => {
    if (!thread) return
    setDroppingTerminal(true)
    setError(null)
    try {
      const res = await api.dropThreadToTerminal(thread.id)
      if (thread.engine === 'live') {
        const mode = res.shared_terminal ? 'shared' : 'owned'
        terminalHandoffs.set(thread.id, mode)
        setHandoffMode(mode)
      }
      terminalViews.set(thread.id, res.session.name)
      setTerminalView(res.session.name)
    } catch (err) {
      setError(errorText(err))
    } finally {
      setDroppingTerminal(false)
    }
  }

  /** Back to the chat; turns typed in the terminal are pulled into the transcript. */
  const showChatView = () => {
    if (!thread || !terminalView) return
    terminalViews.delete(thread.id)
    setTerminalView(null)
    if (!running) void pullTerminalTurns()
    requestAnimationFrame(() => jumpTranscript('bottom'))
  }

  const threadIsLive = thread?.engine === 'live'
  const threadEngineCaps = thread ? engines[thread.harness_id] : undefined
  // Shared live engines can attach a terminal to the running writer mid-turn; others cannot.
  const terminalMidTurnOk = Boolean(threadIsLive && threadEngineCaps?.shared_terminal)
  // Dropping to the terminal now would give the session a second writer.
  const terminalBlocked = running && !terminalMidTurnOk

  // Stable handles for MessageItem (memoized): the ref always points at this render's handlers.
  const messageActions = useRef<MessageActions>(null as unknown as MessageActions)
  messageActions.current = {
    copyMessageRef,
    toggleMenu: (msgId, kind) =>
      setOpenMenu((cur) => (cur?.msgId === msgId && cur.kind === kind ? null : { msgId, kind })),
    fork: (msgId, targetHarness) => void handleForkFromMessage(msgId, targetHarness),
    answerPermission,
    openThread: (id) => openThread(id),
    openTerminalView,
    speakMessage: (msgId, text) => void speech.speak(msgId, text),
    warmSpeech: () => {
      // Once per session: the model takes ~10 s to load and then stays warm by itself.
      if (warmedSpeech.current) return
      warmedSpeech.current = true
      void api.startTts().catch(() => undefined)
    },
  }

  const activeThreadsCount = threads.filter((t) => !t.archived).length
  const archivedThreadsCount = threads.filter((t) => Boolean(t.archived)).length
  const filteredThreads = threads.filter((t) => {
    if (Boolean(t.archived) !== showArchived) return false
    if (filterHarness !== 'all' && t.harness_id !== filterHarness) return false
    return true
  })

  const openThread = (id: string) => {
    setRevealedThreadId(null)
    onSelectThread(id)
  }

  const startNewChat = () => {
    setShowNewForm(true)
    setCollapsed(false)
  }

  // Desktop-only slim rail shown while the thread list is collapsed.
  const threadRail = (
    <div className="flex flex-col items-center gap-1.5 h-full w-12 shrink-0 py-3 bg-slate-900/60 border-r border-slate-800/80">
      <button
        onClick={() => setCollapsed(false)}
        title="Expand thread list"
        aria-label="Expand thread list"
        aria-expanded={false}
        aria-controls={`${uid}-chat-thread-list`}
        className={`rounded-lg p-2 text-slate-400 hover:bg-slate-800 hover:text-slate-100 transition-colors ${FOCUS_RING}`}
      >
        <PanelLeftOpen className="h-4 w-4" />
      </button>
      <button
        onClick={startNewChat}
        title="New Agent Chat"
        aria-label="New Agent Chat"
        className={`rounded-lg p-2 bg-cyan-500/15 hover:bg-cyan-500/25 border border-cyan-500/30 text-cyan-200 transition-colors ${FOCUS_RING}`}
      >
        <MessageSquarePlus className="h-4 w-4" />
      </button>
    </div>
  )

  const threadSidebar = (
    <div
      id={`${uid}-chat-thread-list`}
      className="flex flex-col h-full w-full lg:w-72 shrink-0 bg-slate-900/60 lg:border-r border-slate-800/80"
    >
      <div className="p-3 border-b border-slate-800/80 space-y-2.5">
        <div className="flex gap-1.5">
          <button
            onClick={() => setShowNewForm((v) => !v)}
            aria-expanded={showNewForm}
            className={`flex-1 inline-flex items-center justify-center gap-1.5 whitespace-nowrap rounded-lg bg-cyan-500/15 hover:bg-cyan-500/25 border border-cyan-500/30 px-3 py-2 text-xs font-medium text-cyan-200 transition-colors ${FOCUS_RING}`}
          >
            <MessageSquarePlus className="h-3.5 w-3.5" />
            New Agent Chat
          </button>
          <button
            onClick={() => setShowResumePicker(true)}
            title="Resume session: pick up a session started in a harness CLI (or elsewhere)"
            aria-label="Resume session"
            className={`inline-flex items-center justify-center gap-1 whitespace-nowrap rounded-lg bg-slate-900 hover:bg-slate-800 border border-slate-800 px-2.5 py-2 text-xs font-medium text-slate-300 transition-colors ${FOCUS_RING}`}
          >
            <History className="h-3.5 w-3.5 text-cyan-400" />
            Resume
          </button>
          <button
            onClick={() => setCollapsed(true)}
            title="Collapse thread list"
            aria-label="Collapse thread list"
            aria-expanded={true}
            aria-controls={`${uid}-chat-thread-list`}
            className={`hidden lg:inline-flex items-center justify-center rounded-lg bg-slate-900 hover:bg-slate-800 border border-slate-800 px-2 py-2 text-slate-400 hover:text-slate-100 transition-colors ${FOCUS_RING}`}
          >
            <PanelLeftClose className="h-3.5 w-3.5" />
          </button>
        </div>

        {showNewForm && (
          <div className="rounded-lg bg-slate-950 border border-slate-800 p-3 space-y-2.5 text-xs">
            <div>
              <div className="text-[11px] text-slate-400 mb-1">Harness</div>
              {harnessIds.length === 0 && (
                <div className="text-[11px] text-slate-500">
                  {harnesses.length === 0 ? 'Checking installed agents…' : 'No agent CLI is installed on this machine.'}
                </div>
              )}
              <div className="grid grid-cols-2 gap-1">
                {harnessIds.map((hid) => {
                  const info = harnesses.find((h) => h.id === hid)
                  const selected = newHarness === hid
                  return (
                    <button
                      key={hid}
                      onClick={() => setNewHarness(hid)}
                      aria-pressed={selected}
                      className={`inline-flex items-center gap-1.5 rounded-md px-2 py-1.5 text-[11px] font-medium capitalize border transition-colors ${
                        selected
                          ? 'bg-cyan-500/20 border-cyan-500/40 text-cyan-200'
                          : 'bg-slate-900 border-slate-800 text-slate-300 hover:bg-slate-800'
                      }`}
                    >
                      <span
                        className={`inline-block h-1.5 w-1.5 shrink-0 rounded-full ${
                          info?.authenticated ? 'bg-emerald-400' : 'bg-amber-400'
                        }`}
                      />
                      <HarnessIcon harness={hid} className="h-3.5 w-3.5" />
                      <span className="truncate">{shortHarnessLabel(hid)}</span>
                    </button>
                  )
                })}
              </div>
            </div>

            <div>
              <label className="text-[11px] text-slate-400 block mb-1">Workspace</label>
              <input
                name="workspace-directory"
                autoComplete="off"
                data-1p-ignore="true"
                data-lpignore="true"
                data-form-type="other"
                value={newWorkspace}
                placeholder="Default working directory"
                onChange={(e) => setNewWorkspace(e.target.value)}
                className="w-full rounded-md bg-slate-900 border border-slate-800 px-2 py-1.5 text-xs font-mono text-slate-200 focus:outline-none focus:border-cyan-500"
              />
            </div>

            <div>
              <label className="text-[11px] text-slate-400 block mb-1">Model override (optional)</label>
              <input
                name="model-override"
                autoComplete="off"
                data-1p-ignore="true"
                data-lpignore="true"
                data-form-type="other"
                value={newModel}
                onChange={(e) => setNewModel(e.target.value)}
                placeholder="default"
                className="w-full rounded-md bg-slate-900 border border-slate-800 px-2 py-1.5 text-xs font-mono text-slate-200 placeholder:text-slate-600 focus:outline-none focus:border-cyan-500"
              />
            </div>

            <label className="flex items-center gap-2 rounded-md border border-slate-800 bg-slate-900/70 px-2.5 py-1.5 text-[11px] text-slate-300 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={newSkipPermissions}
                onChange={(e) => setNewSkipPermissions(e.target.checked)}
                className="rounded border-slate-700 bg-slate-950 text-amber-400 focus:ring-amber-500/40"
              />
              <span>Skip permissions</span>
              <span className="text-[10px] text-slate-500">(bypass / --dangerously-skip-permissions)</span>
            </label>

            <button
              disabled={creating || !newHarness}
              onClick={handleCreateThread}
              className="w-full rounded-md bg-cyan-500 hover:bg-cyan-400 text-slate-950 font-semibold py-1.5 text-xs disabled:opacity-50"
            >
              {creating ? 'Creating...' : 'Start Thread'}
            </button>
          </div>
        )}

        <div className="flex gap-1 overflow-x-auto">
          {['all', ...harnessIds].map((f) => (
            <button
              key={f}
              onClick={() => setFilterHarness(f)}
              aria-pressed={filterHarness === f}
              className={`inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px] capitalize shrink-0 transition ${
                f === 'all'
                  ? filterHarness === f
                    ? 'border-slate-700 bg-slate-800 text-slate-100 font-medium'
                    : 'border-transparent text-slate-400 hover:text-slate-200'
                  : `${HARNESS_BADGE[f] ?? 'bg-slate-800 text-slate-300 border-slate-700'} ${
                      filterHarness === f ? 'font-medium ring-1 ring-current' : 'opacity-60 hover:opacity-100'
                    }`
              }`}
            >
              {f !== 'all' && <HarnessIcon harness={f} />}
              {f === 'all' ? 'All' : shortHarnessLabel(f)}
            </button>
          ))}
        </div>

        {/* Active vs Archived toggle */}
        <div className="grid grid-cols-2 gap-1 rounded-lg bg-slate-950/80 border border-slate-800/80 p-0.5 text-[11px]">
          <button
            onClick={() => setShowArchived(false)}
            className={`rounded-md px-2 py-1 font-medium transition-colors ${
              !showArchived ? 'bg-slate-800 text-slate-100' : 'text-slate-400 hover:text-slate-200'
            }`}
          >
            Active ({activeThreadsCount})
          </button>
          <button
            onClick={() => setShowArchived(true)}
            className={`inline-flex items-center justify-center gap-1 rounded-md px-2 py-1 font-medium transition-colors ${
              showArchived ? 'bg-slate-800 text-cyan-300' : 'text-slate-400 hover:text-slate-200'
            }`}
          >
            <Archive className="h-3 w-3" />
            Archived ({archivedThreadsCount})
          </button>
        </div>
      </div>

      <div className="flex-1 overflow-y-auto p-2 space-y-1">
        {filteredThreads.length === 0 ? (
          <div className="p-4 text-center text-xs text-slate-500">
            {showArchived
              ? 'No archived threads yet.'
              : 'No active threads yet. Click New Agent Chat to start talking to Claude, Codex, OpenCode, Antigravity, or Hermes.'}
          </div>
        ) : (
          filteredThreads.map((t) => {
            const active = t.id === activeThreadId
            const isRenamingThis = renamingThreadId === t.id
            const actionsRevealed = revealedThreadId === t.id && !isRenamingThis
            const actionId = `thread-actions-${t.id}`
            return (
              <div
                key={t.id}
                role="button"
                tabIndex={isRenamingThis ? -1 : 0}
                aria-label={`Open ${t.title}`}
                aria-current={active ? 'true' : undefined}
                onPointerDown={(e) => {
                  suppressThreadClick.current = false
                  if (
                    !e.isPrimary || e.pointerType === 'mouse' || isRenamingThis ||
                    window.matchMedia('(min-width: 64rem)').matches ||
                    (e.target as Element).closest('button, input')
                  ) return
                  const width = e.currentTarget.querySelector<HTMLElement>('[data-thread-actions]')?.offsetWidth ?? 0
                  if (!width) return
                  threadSwipe.current = {
                    pointerId: e.pointerId,
                    x: e.clientX,
                    y: e.clientY,
                    width,
                    initialReveal: actionsRevealed ? width : 0,
                    horizontal: false,
                  }
                  e.currentTarget.setPointerCapture(e.pointerId)
                }}
                onPointerMove={(e) => {
                  const start = threadSwipe.current
                  if (start?.pointerId !== e.pointerId) return
                  const dx = e.clientX - start.x
                  const dy = e.clientY - start.y
                  if (!start.horizontal) {
                    if (Math.abs(dx) < 6 || Math.abs(dx) <= Math.abs(dy) * 1.3) return
                    start.horizontal = true
                    e.currentTarget.dataset.swiping = ''
                  }
                  const reveal = Math.max(0, Math.min(start.width, start.initialReveal - dx))
                  e.currentTarget.style.setProperty('--thread-reveal', `${reveal}px`)
                }}
                onPointerUp={(e) => {
                  const start = threadSwipe.current
                  if (start?.pointerId !== e.pointerId) return
                  threadSwipe.current = null
                  delete e.currentTarget.dataset.swiping
                  e.currentTarget.style.removeProperty('--thread-reveal')
                  if (!start.horizontal) return
                  suppressThreadClick.current = true
                  const dx = e.clientX - start.x
                  if (Math.abs(dx) < 36) return
                  setRevealedThreadId(dx < 0 ? t.id : null)
                }}
                onPointerCancel={(e) => {
                  threadSwipe.current = null
                  delete e.currentTarget.dataset.swiping
                  e.currentTarget.style.removeProperty('--thread-reveal')
                }}
                onClick={(e) => {
                  if (isRenamingThis || (e.detail > 0 && suppressThreadClick.current)) return
                  openThread(t.id)
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Escape' && actionsRevealed) {
                    e.preventDefault()
                    setRevealedThreadId(null)
                    e.currentTarget.querySelector<HTMLButtonElement>('button[aria-controls]')?.focus()
                    return
                  }
                  if (isRenamingThis || e.target !== e.currentTarget) return
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    openThread(t.id)
                  }
                }}
                className={`group relative touch-pan-y touch-pinch-zoom overflow-hidden rounded-lg px-2.5 py-1.5 cursor-pointer border transition-colors select-none [--thread-action-width:9rem] lg:touch-auto ${FOCUS_RING} ${
                  actionsRevealed ? '[--thread-reveal:var(--thread-action-width)]' : '[--thread-reveal:0px]'
                } ${
                  active
                    ? 'bg-cyan-500/10 border-cyan-500/30'
                    : 'bg-transparent border-transparent hover:bg-slate-800/50'
                }`}
              >
                <div className="min-w-0 transition-transform group-data-[swiping]:transition-none motion-reduce:transition-none max-lg:-translate-x-[var(--thread-reveal)]">
                  <div className="flex min-h-11 items-center gap-2 lg:min-h-0 lg:group-hover:pr-16 lg:group-focus-within:pr-16">
                    <span
                      title={shortHarnessLabel(t.harness_id)}
                      className={`grid size-6 shrink-0 place-items-center rounded-md border ${
                        HARNESS_BADGE[t.harness_id] ?? 'bg-slate-800 text-slate-300 border-slate-700'
                      }`}
                    >
                      <HarnessIcon harness={t.harness_id} className="h-3.5 w-3.5" />
                      <span className="sr-only">{shortHarnessLabel(t.harness_id)}</span>
                    </span>
                    {isRenamingThis ? (
                    <div
                      className="flex min-w-0 flex-1 items-center gap-1"
                      onClick={(e) => e.stopPropagation()}
                    >
                      <input
                        autoFocus
                        name="thread-title-rename"
                        autoComplete="off"
                        data-1p-ignore="true"
                        data-lpignore="true"
                        data-form-type="other"
                        value={renameDraft}
                        onChange={(e) => setRenameDraft(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') commitRename(t.id, renameDraft)
                          if (e.key === 'Escape') setRenamingThreadId(null)
                        }}
                        onBlur={() => commitRename(t.id, renameDraft)}
                        className="w-full min-w-0 rounded bg-slate-950 border border-cyan-500/60 px-1.5 py-0.5 text-xs text-slate-100 focus:outline-none"
                      />
                    </div>
                    ) : (
                      <div className="min-w-0 flex-1">
                        <div className="truncate text-sm leading-snug font-semibold text-slate-100" title={t.title}>
                          {t.title}
                        </div>
                        <div className="truncate font-mono text-[10px] text-slate-500">{t.workspace_path}</div>
                      </div>
                    )}
                    {t.forked_from_thread_id && (
                      <GitFork className="h-3 w-3 shrink-0 text-slate-500" aria-label="Forked branch thread" />
                    )}
                    {t.status === 'running' && (
                      <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-cyan-400 animate-pulse" aria-label="Running" />
                    )}
                    {!isRenamingThis && (
                      <button
                        onClick={(e) => {
                          e.stopPropagation()
                          setRevealedThreadId(actionsRevealed ? null : t.id)
                        }}
                        aria-label={`${actionsRevealed ? 'Hide' : 'Show'} actions for ${t.title}`}
                        aria-expanded={actionsRevealed}
                        aria-controls={actionId}
                        className="ml-auto grid size-11 place-items-center rounded-md text-slate-400 hover:bg-slate-800 hover:text-slate-100 lg:hidden"
                      >
                        <MoreHorizontal className="size-5" />
                      </button>
                    )}
                  </div>
                </div>
                {!isRenamingThis && (
                  <div
                    id={actionId}
                    data-thread-actions
                    className={`absolute inset-y-0 right-0 flex w-[var(--thread-action-width)] items-stretch bg-slate-900 max-lg:[clip-path:inset(0_0_0_calc(var(--thread-action-width)_-_var(--thread-reveal)))] max-lg:transition-[clip-path] group-data-[swiping]:transition-none motion-reduce:transition-none lg:visible lg:pointer-events-auto lg:bottom-auto lg:right-2.5 lg:top-1.5 lg:w-auto lg:items-center lg:gap-0.5 lg:bg-transparent lg:opacity-0 lg:transition-opacity lg:group-hover:opacity-100 lg:group-focus-within:opacity-100 ${
                      actionsRevealed ? '' : 'invisible pointer-events-none group-data-[swiping]:visible'
                    }`}
                  >
                    <button
                      onClick={(e) => {
                        e.stopPropagation()
                        setRevealedThreadId(null)
                        setRenamingThreadId(t.id)
                        setRenameDraft(t.title)
                      }}
                      className="grid min-h-11 flex-1 place-items-center bg-sky-500/20 text-sky-300 hover:bg-sky-500/30 lg:min-h-0 lg:bg-transparent lg:p-1 lg:text-slate-500 lg:hover:text-sky-300"
                      title="Rename thread"
                    >
                      <Pencil className="size-[18px] lg:size-3" />
                    </button>
                    <button
                      onClick={(e) => {
                        e.stopPropagation()
                        setRevealedThreadId(null)
                        handleToggleArchive(t)
                      }}
                      className={`grid min-h-11 flex-1 place-items-center lg:min-h-0 lg:bg-transparent lg:p-1 lg:text-slate-500 ${
                        t.archived ? 'bg-emerald-500/20 text-emerald-300 hover:bg-emerald-500/30 lg:hover:text-emerald-300'
                          : 'bg-amber-500/20 text-amber-300 hover:bg-amber-500/30 lg:hover:text-amber-300'
                      }`}
                      title={t.archived ? 'Unarchive thread' : 'Archive thread'}
                    >
                      {t.archived ? (
                        <ArchiveRestore className="size-[18px] lg:size-3.5" />
                      ) : (
                        <Archive className="size-[18px] lg:size-3.5" />
                      )}
                    </button>
                    <button
                      onClick={(e) => {
                        e.stopPropagation()
                        setRevealedThreadId(null)
                        handleDeleteThread(t.id)
                      }}
                      className="grid min-h-11 flex-1 place-items-center bg-rose-500/20 text-rose-300 hover:bg-rose-500/30 lg:min-h-0 lg:bg-transparent lg:p-1 lg:text-slate-500 lg:hover:text-rose-300"
                      title="Delete thread"
                    >
                      <Trash2 className="size-[18px] lg:size-3.5" />
                    </button>
                  </div>
                )}
              </div>
            )
          })
        )}
      </div>
    </div>
  )

  // Badge on the phone options button: attachments plus settings changed from the defaults.
  const composerOptionCount =
    attachedContextIds.length +
    (pastedRefCount > 0 ? 1 : 0) +
    (thread?.model ? 1 : 0) +
    (thread?.effort ? 1 : 0) +
    (thread && (thread.permission_mode || 'auto') !== 'auto' ? 1 : 0)

  // Header details and actions: inline when the thread pane is at least 40rem wide; behind the
  // hamburger when it is narrower (phones, narrow split panes). @chat: is a container query on the pane.
  const headerDetails = thread ? (
    <>
      <span className="inline-flex min-w-0 max-w-[260px] items-center gap-1">
        <FolderOpen className="h-3 w-3 shrink-0" />
        <span className="truncate">{thread.workspace_path}</span>
      </span>
      <ThreadIdChip threadId={thread.id} sessionId={thread.provider_session_id} />
      {thread.forked_from_thread_id && (
        <button
          onClick={() => onSelectThread(thread.forked_from_thread_id ?? null)}
          title={`Jump to parent thread (${thread.forked_from_thread_id})`}
          className="inline-flex items-center gap-1 rounded bg-slate-800/90 hover:bg-slate-700 border border-slate-700/80 px-1.5 py-0.5 text-[10px] text-cyan-300 transition-colors"
        >
          <GitFork className="h-2.5 w-2.5" />
          Forked from {thread.forked_from_thread_id.slice(0, 8)}
        </button>
      )}
      {(thread.input_tokens > 0 || thread.output_tokens > 0) && (
        <span className="tabular-nums text-slate-500">
          {thread.input_tokens.toLocaleString()} in / {thread.output_tokens.toLocaleString()} out
          {thread.total_cost_usd > 0 ? ` · $${thread.total_cost_usd.toFixed(4)}` : ''}
        </span>
      )}
    </>
  ) : null

  const startHeaderRename = (title: string) => {
    setHeaderRenameDraft(title)
    setRenamingHeader(true)
    setMobileActionsOpen(false)
    setMobileInfoOpen(false)
  }

  const headerActions = thread ? (
    <>
      <button onClick={() => startHeaderRename(thread.title)} className={`${HEADER_BTN} @chat:hidden`}>
        <Pencil className="h-3.5 w-3.5" />
        Rename
      </button>
      {!threadIsLive && (
        <SwitchToLiveButton
          liveAvailable={Boolean(threadEngineCaps)}
          disabled={running || switchingEngine}
          disabledReason={running ? "Can't switch engine while a turn is running" : 'Switching...'}
          onSwitch={() => void handleSwitchEngine('live')}
        />
      )}
      <AgentInboxButton
        key={thread.id}
        thread={thread}
        refreshKey={agentMsgTick}
        className={HEADER_BTN}
        onThreadChange={(t) => {
          setThread((prev) => (prev?.id === t.id ? { ...prev, accept_agent_messages: t.accept_agent_messages } : prev))
          void onRefreshThreads()
        }}
        onOpenThread={openThread}
        threadTitle={(id) => threads.find((t) => t.id === id)?.title}
      />
      <button
        type="button"
        aria-pressed={Boolean(thread.can_spawn_agents)}
        onClick={async () => {
          const next = !thread.can_spawn_agents
          try {
            const res = await api.updateChatThread(thread.id, { can_spawn_agents: next })
            setThread((prev) => (prev?.id === res.thread.id ? { ...prev, can_spawn_agents: res.thread.can_spawn_agents } : prev))
            await onRefreshThreads()
          } catch (err) {
            setError(errorText(err))
          }
        }}
        className={`${HEADER_BTN} ${
          thread.can_spawn_agents
            ? 'border-violet-500/40 bg-violet-500/15 text-violet-200 hover:bg-violet-500/25'
            : ''
        }`}
        title={
          thread.can_spawn_agents
            ? 'IAM: This agent can spawn other tmux/live agents via Shared Brain (click to revoke)'
            : 'IAM: Grant this agent permission to spawn other tmux/live agents via Shared Brain'
        }
      >
        <Bot className={`h-3.5 w-3.5 ${thread.can_spawn_agents ? 'text-violet-300' : 'text-slate-400'}`} />
        <span className="@chat:@max-chatwide:hidden">{thread.can_spawn_agents ? 'Spawn: On' : 'Spawn: Off'}</span>
      </button>
      <button
        onClick={() => handleToggleArchive(thread)}
        className={HEADER_BTN}
        title={thread.archived ? 'Restore thread from archive' : 'Archive this thread'}
      >
        {thread.archived ? (
          <ArchiveRestore className="h-3.5 w-3.5 text-amber-300" />
        ) : (
          <Archive className="h-3.5 w-3.5 text-slate-400" />
        )}
        <span className="@chat:@max-chatwide:hidden">{thread.archived ? 'Unarchive' : 'Archive'}</span>
      </button>
      <div
        role="group"
        aria-label="Thread view"
        className="inline-flex shrink-0 items-center rounded-lg border border-slate-700 bg-slate-900 p-0.5 @max-chat:w-full"
      >
        <button
          type="button"
          aria-pressed={!terminalView}
          onClick={showChatView}
          className={viewSwitchClass(!terminalView)}
          title="Chat view of this thread"
        >
          <MessageSquare className="h-3.5 w-3.5" />
          Chat
        </button>
        <button
          type="button"
          aria-pressed={Boolean(terminalView)}
          disabled={!terminalView && (droppingTerminal || terminalBlocked)}
          onClick={() => void (terminalView ? undefined : openTerminalView())}
          aria-describedby={terminalBlocked && !terminalView ? `${uid}-drop-terminal-hint` : undefined}
          className={viewSwitchClass(Boolean(terminalView))}
          title={
            terminalMidTurnOk
              ? "This thread's live terminal: the same session as the chat, usable at any time."
              : running
                ? 'A turn is still running. Wait for it to finish (or press Stop): the terminal would be a second writer.'
                : "Continue this exact session in its terminal. Sending from the chat again takes it back."
          }
        >
          {droppingTerminal ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
          ) : terminalBlocked && !terminalView ? (
            <Hourglass className="h-3.5 w-3.5" />
          ) : (
            <Terminal className="h-3.5 w-3.5" />
          )}
          Terminal
          {running && terminalMidTurnOk && !terminalView && (
            <span className="h-1.5 w-1.5 rounded-full bg-emerald-400 animate-pulse" aria-hidden="true" />
          )}
        </button>
      </div>
    </>
  ) : null

  return (
    <div
      className={`relative flex min-h-56 overflow-hidden bg-slate-900/40 sm:rounded-xl sm:border sm:border-slate-800/80 ${
        mode === 'list' ? 'flex-none' : 'min-w-0 flex-1'
      }`}
    >
      {showResumePicker && (
        <ResumeSessionPicker
          installed={harnessIds}
          engines={engines}
          harnessLabel={shortHarnessLabel}
          harnessBadge={(hid) => HARNESS_BADGE[hid] ?? 'bg-slate-800 text-slate-300 border-slate-700'}
          defaultWorkspace={newWorkspace.trim() || undefined}
          onClose={() => setShowResumePicker(false)}
          onOpenThread={openThread}
          onAdopted={handleResumeAdopted}
        />
      )}

      {/* Thread list: full page below lg (alternating with the conversation), a sidebar on
          desktop that collapses to a slim rail. */}
      {mode !== 'pane' && (
        <div
          className={`${showMobileList ? 'flex' : 'hidden'} w-full min-w-0 lg:relative lg:flex lg:shrink-0 lg:overflow-hidden ${
            listCollapsed ? 'lg:w-12' : 'lg:w-72'
          }`}
        >
          {/* Slim rail underneath when collapsed */}
          <div
            aria-hidden={!listCollapsed || undefined}
            className={`hidden lg:flex w-12 shrink-0 transition-opacity duration-[330ms] ease-[cubic-bezier(0.22,1,0.36,1)] motion-reduce:transition-none ${
              listCollapsed ? 'opacity-100' : 'opacity-0 pointer-events-none'
            }`}
          >
            {threadRail}
          </div>
          {/* GPU-composited slide for threadSidebar so the chat pane only lays out once */}
          <div
            aria-hidden={listCollapsed || undefined}
            className={`w-full lg:absolute lg:inset-y-0 lg:left-0 lg:z-20 lg:w-72 lg:will-change-transform lg:transition-[transform,opacity] lg:duration-[330ms] lg:ease-[cubic-bezier(0.22,1,0.36,1)] motion-reduce:transition-none ${
              listCollapsed ? 'lg:-translate-x-full lg:opacity-0 lg:pointer-events-none' : 'lg:translate-x-0 lg:opacity-100'
            }`}
          >
            {threadSidebar}
          </div>
        </div>
      )}

      {mode !== 'list' && (
      <div
        className={`${mode === 'pane' || !showMobileList ? 'flex' : 'hidden'} lg:flex flex-1 flex-col min-w-0 bg-slate-950/60 relative @container`}
        onDragOver={(e) => {
          if (!thread || terminalView || !e.dataTransfer.types.includes('Files')) return
          e.preventDefault()
          setDraggingImages(true)
        }}
        onDragLeave={(e) => {
          if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDraggingImages(false)
        }}
        onDrop={(e) => {
          setDraggingImages(false)
          if (!thread || terminalView || !e.dataTransfer.types.includes('Files')) return
          e.preventDefault()
          const files = imageFiles(e.dataTransfer)
          if (files.length) addImages(files)
          else setError('Only images can be attached.')
        }}
      >
        {draggingImages && (
          <div className="pointer-events-none absolute inset-2 z-40 grid place-items-center rounded-xl border-2 border-dashed border-cyan-500/60 bg-slate-950/80 text-sm text-cyan-200">
            Drop images to attach them
          </div>
        )}
        {/* Header */}
        <div className="border-b border-slate-800/80 bg-slate-900/70">
        <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1 px-2 py-2 @chat:px-4 @chat:py-3">
          <div className="flex items-center gap-2 @chat:gap-2.5 min-w-0 flex-1 basis-56">
            <button
              onClick={onShowThreadList}
              className={`lg:hidden min-h-11 min-w-11 shrink-0 inline-flex items-center justify-center gap-1 rounded-lg border border-slate-800 bg-slate-900 hover:bg-slate-800 px-2 py-1.5 text-xs text-slate-300 hover:text-slate-100 transition-colors ${FOCUS_RING}`}
              aria-label="Back to thread list"
              title="Back to thread list"
            >
              <ArrowLeft className="h-3.5 w-3.5" />
              <span className="hidden @chat:inline">Threads</span>
            </button>
            {thread ? (
              <div className="min-w-0">
                <div className="flex items-center gap-2">
                  <span
                    className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase border shrink-0 ${
                      HARNESS_BADGE[thread.harness_id] ?? 'bg-slate-800 text-slate-300 border-slate-700'
                    }`}
                  >
                    <HarnessIcon harness={thread.harness_id} className="h-3 w-3" />
                    {thread.harness_id}
                  </span>
                  {renamingHeader ? (
                    <div className="flex items-center gap-1 min-w-0 flex-1">
                      <input
                        autoFocus
                        name="chat-header-title-rename"
                        autoComplete="off"
                        data-1p-ignore="true"
                        data-lpignore="true"
                        data-form-type="other"
                        value={headerRenameDraft}
                        onChange={(e) => setHeaderRenameDraft(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') commitRename(thread.id, headerRenameDraft)
                          if (e.key === 'Escape') setRenamingHeader(false)
                        }}
                        className="w-full min-w-0 max-w-md rounded-md bg-slate-950 border border-cyan-500/70 px-2 py-0.5 text-base md:text-sm font-semibold text-slate-100 focus:outline-none"
                      />
                      <button
                        onClick={() => commitRename(thread.id, headerRenameDraft)}
                        className="rounded p-1 text-emerald-400 hover:bg-slate-800"
                        title="Save title"
                      >
                        <Check className="h-3.5 w-3.5" />
                      </button>
                      <button
                        onClick={() => setRenamingHeader(false)}
                        className="rounded p-1 text-slate-400 hover:bg-slate-800"
                        title="Cancel"
                      >
                        <X className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  ) : (
                    <div className="group/title flex items-center gap-1.5 min-w-0">
                      <h2 className="min-w-0 truncate text-sm font-semibold text-slate-100">
                        <button
                          onClick={() => {
                            setMobileActionsOpen(false)
                            setMobileInfoOpen((open) => !open)
                          }}
                          aria-expanded={mobileInfoOpen}
                          aria-controls={`${uid}-chat-mobile-thread-info`}
                          className={`flex min-h-11 w-full items-center gap-1 rounded text-left @chat:hidden ${FOCUS_RING}`}
                        >
                          <span className="truncate">{thread.title}</span>
                          <ChevronDown className={`size-3 shrink-0 text-slate-400 ${mobileInfoOpen ? 'rotate-180' : ''}`} />
                        </button>
                        <span
                          onDoubleClick={() => startHeaderRename(thread.title)}
                          title="Double-click or click pencil to rename"
                          className="hidden cursor-text @chat:inline"
                        >
                          {thread.title}
                        </span>
                      </h2>
                      <button
                        onClick={() => startHeaderRename(thread.title)}
                        title="Rename thread"
                        className="hidden rounded p-1 text-slate-500 hover:bg-slate-800 hover:text-cyan-300 transition-colors shrink-0 @chat:block"
                      >
                        <Pencil className="h-3 w-3" />
                      </button>
                      {thread.archived && (
                        <span className="rounded bg-amber-500/15 border border-amber-500/35 px-1.5 py-0.5 text-[10px] font-medium text-amber-300 shrink-0">
                          Archived
                        </span>
                      )}
                    </div>
                  )}
                </div>
                <div className="mt-0.5 hidden @chat:flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[11px] text-slate-400 font-mono">
                  {headerDetails}
                </div>
              </div>
            ) : (
              <div className="text-sm font-medium text-slate-300">Unified Agent Chat</div>
            )}
          </div>

          {thread && (
            <div ref={mobileActionsRef} className="relative ml-auto min-w-0 max-w-full @chat:static">
              <button
                onClick={() => {
                  setMobileInfoOpen(false)
                  setMobileActionsOpen((open) => !open)
                }}
                className={`grid size-11 place-items-center rounded-lg border border-slate-800 bg-slate-900 text-slate-300 hover:bg-slate-800 @chat:hidden ${FOCUS_RING}`}
                aria-label={mobileActionsOpen ? 'Hide thread actions' : 'Show thread actions'}
                aria-expanded={mobileActionsOpen}
                aria-controls={`${uid}-chat-mobile-header-panel`}
              >
                {mobileActionsOpen ? <X className="size-4" /> : <Menu className="size-4" />}
              </button>
              <div
                id={`${uid}-chat-mobile-header-panel`}
                className={`${mobileActionsOpen ? 'flex' : 'hidden'} @max-chat:absolute @max-chat:right-0 @max-chat:top-full @max-chat:z-30 @max-chat:mt-1 @max-chat:w-56 @max-chat:max-h-[calc(var(--dashboard-height,100dvh)-7rem)] @max-chat:max-w-[calc(100vw-1rem)] @max-chat:flex-col @max-chat:gap-2 @max-chat:overflow-y-auto @max-chat:rounded-xl @max-chat:border @max-chat:border-slate-700 @max-chat:bg-slate-950 @max-chat:p-2 @max-chat:shadow-xl @chat:flex`}
              >
                <div className="flex flex-col gap-1 @chat:flex-row @chat:flex-wrap @chat:items-center @chat:gap-1.5 @max-chat:[&_[role=radiogroup]]:w-full @max-chat:[&_[role=radio]]:min-h-10 @max-chat:[&_[role=radio]]:flex-1 @max-chat:[&_[role=radio]]:justify-center @max-chat:[&_[role=radio]]:text-sm">
                  {headerActions}
                </div>
                {terminalBlocked && (
                  <p className="px-1 text-[11px] text-amber-300/90 @chat:hidden">
                    Wait for this turn to finish or press Stop to switch to the terminal.
                  </p>
                )}
                {running && terminalMidTurnOk && (
                  <p className="px-1 text-[11px] text-emerald-300/90 @chat:hidden">
                    The terminal shares this running session.
                  </p>
                )}
              </div>
            </div>
          )}
          {paneControls && <div className="ml-auto shrink-0 @chat:ml-0">{paneControls}</div>}
        </div>
        {thread && (
          <div
            id={`${uid}-chat-mobile-thread-info`}
            className={`${mobileInfoOpen ? 'flex' : 'hidden'} flex-wrap items-center gap-x-3 gap-y-1 border-t border-slate-800/80 px-3 py-2 font-mono text-[11px] text-slate-400 @chat:hidden`}
          >
            {headerDetails}
          </div>
        )}
        {thread && terminalBlocked && (
          <div
            id={`${uid}-drop-terminal-hint`}
            role="status"
            className="hidden items-center justify-end gap-1.5 px-4 pb-2 text-[11px] text-amber-300/90 @chat:-mt-1 @chat:flex"
          >
            <Hourglass className="h-3 w-3 shrink-0" />
            <span>Terminal: wait for this turn to finish (or press Stop).</span>
          </div>
        )}
        {thread && running && terminalMidTurnOk && (
          <div className="hidden items-center justify-end gap-1.5 px-4 pb-2 text-[11px] text-emerald-300/90 @chat:-mt-1 @chat:flex">
            <Terminal className="h-3 w-3 shrink-0" />
            <span>The terminal shares this live session: switch any time.</span>
          </div>
        )}
        </div>

        {thread && threadIsLive && handoffMode === 'owned' && !terminalView && (
          <div
            role="status"
            className="mx-4 mt-3 flex items-center gap-2 rounded-lg bg-amber-500/10 border border-amber-500/30 px-3 py-2 text-xs text-amber-200"
          >
            <Terminal className="h-3.5 w-3.5 shrink-0 text-amber-300" />
            This session was continued in the terminal. Sending a message here takes it back.
          </div>
        )}

        {error && (
          <div className="mx-4 mt-3 flex items-start justify-between gap-2 rounded-lg bg-rose-500/10 border border-rose-500/30 px-3 py-2 text-xs text-rose-200">
            <span className="min-w-0 flex-1 break-words">{error}</span>
            {thread && !terminalView && !terminalBlocked && (
              <button
                type="button"
                onClick={() => void openTerminalView()}
                className="shrink-0 inline-flex items-center gap-1 rounded-md border border-rose-400/40 px-2 py-0.5 text-rose-100 hover:bg-rose-500/20"
              >
                <Terminal className="h-3 w-3" />
                Continue in terminal
              </button>
            )}
            <button
              onClick={() => setError(null)}
              aria-label="Dismiss error"
              className="shrink-0 rounded p-0.5 text-rose-300/70 hover:text-rose-100"
            >
              <X className="h-3 w-3" />
            </button>
          </div>
        )}

        {thread && terminalView ? (
          <div className="flex min-h-0 flex-1 flex-col border-t border-slate-800/80">
            <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 px-3 py-1.5 text-[11px] text-slate-400">
              <span className="inline-flex min-w-0 flex-1 items-center gap-1.5">
                <Terminal className="h-3 w-3 shrink-0 text-cyan-400" />
                <span className="truncate">
                  {terminalMidTurnOk
                    ? 'Same live session as the chat. Switch back any time.'
                    : 'Continuing this session in its CLI. Back in the chat, sending a message takes it back.'}
                </span>
              </span>
              <button
                type="button"
                onClick={() => onAttachTerminalSession(terminalView)}
                className="shrink-0 text-slate-400 underline-offset-2 hover:text-slate-100 hover:underline"
              >
                Open on Terminal page
              </button>
              <button
                type="button"
                onClick={showChatView}
                className="shrink-0 inline-flex items-center gap-1 rounded-md border border-slate-700 px-2 py-0.5 text-slate-200 hover:bg-slate-800"
              >
                <MessageSquare className="h-3 w-3" />
                Back to chat
              </button>
            </div>
            <div className="min-h-0 flex-1">
              <ThreadTerminal key={terminalView} sessionName={terminalView} />
            </div>
          </div>
        ) : (
        <>
        {/* Messages */}
        <div className="relative min-h-0 flex-1">
        <div
          ref={transcriptRef}
          onScroll={handleTranscriptScroll}
          role="region"
          aria-label="Chat transcript"
          tabIndex={0}
          className="h-full overflow-y-auto overscroll-contain focus-visible:outline-cyan-500"
        >
          <div ref={transcriptContentRef} className="flex min-h-full flex-col space-y-4 p-2.5 @chat:p-4">
          {!thread ? (
            <div className="flex flex-1 flex-col items-center justify-center text-center gap-3 p-6">
              {mode === 'pane' ? (
                <>
                  <Columns2 className="h-9 w-9 text-cyan-400/60" />
                  <div className="text-sm font-semibold text-slate-200">Empty pane</div>
                  <p className="max-w-xs text-xs leading-relaxed text-slate-400">
                    Pick a thread in the list to show it here, or start a new chat there.
                  </p>
                </>
              ) : (
                <>
                  <Bot className="h-10 w-10 text-cyan-400/70" />
                  <div className="text-base font-semibold text-slate-100">Unified Multi-Harness Chat</div>
                  <p className="text-xs text-slate-400 max-w-md leading-relaxed">
                    Converse with <strong>Claude Code</strong>, <strong>Codex CLI</strong>, and <strong>Antigravity</strong> in one place—with streaming output, collapsible tool cards, and a <strong>Terminal</strong> view of every thread: the same session in its CLI, one click away.
                  </p>
                  <button
                    onClick={startNewChat}
                    className="mt-1 inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/15 hover:bg-cyan-500/25 border border-cyan-500/30 px-4 py-2 text-xs font-medium text-cyan-200"
                  >
                    <MessageSquarePlus className="h-4 w-4" />
                    Start a New Chat
                  </button>
                </>
              )}
            </div>
          ) : loadingThread ? (
            <div className="flex flex-1 items-center justify-center gap-2 text-xs text-slate-400">
              <Loader2 className="h-4 w-4 animate-spin text-cyan-400" />
              Loading messages...
            </div>
          ) : messages.length === 0 ? (
            <div className="flex flex-1 flex-col items-center justify-center text-center gap-2 text-slate-400 p-6">
              <Bot className="h-8 w-8 text-slate-600" />
              <div className="text-sm text-slate-200">
                Ready to chat with <strong className="capitalize">{thread.harness_id}</strong>
              </div>
              <p className="text-xs text-slate-500 font-mono">{thread.workspace_path}</p>
            </div>
          ) : (
            <>
            {windowStart > 0 && (
              <div ref={earlierSentinel} className="flex flex-wrap items-center justify-center gap-2 py-1 text-xs text-slate-400">
                <button
                  type="button"
                  onClick={() => showEarlier()}
                  className="rounded-md border border-slate-800 bg-slate-900 px-2.5 py-1 hover:bg-slate-800 hover:text-slate-100"
                >
                  Show {Math.min(TRANSCRIPT_WINDOW, windowStart)} earlier
                </button>
                <button
                  type="button"
                  onClick={() => showEarlier(true)}
                  className="rounded-md px-2 py-1 text-slate-500 hover:text-slate-200"
                >
                  Show all {windowStart}
                </button>
              </div>
            )}
            <ImageBaseContext.Provider value={thread.workspace_path}>
            {messages.slice(windowStart).map((m, j) => (
              <MessageItem
                key={m.id}
                m={m}
                isLast={windowStart + j === messages.length - 1}
                harnessId={thread.harness_id}
                harnessIds={harnessIds}
                openMenuKind={openMenu?.msgId === m.id ? openMenu.kind : null}
                copied={copiedAction?.startsWith(`${m.id}:`) ? copiedAction.slice(m.id.length + 1) : null}
                forkingAny={forkingMsgId !== null}
                forkingThis={forkingMsgId === m.id}
                cards={permCards[m.id]}
                speaking={speech.speakingId === m.id ? speech.state : null}
                wsReady={wsReady}
                terminalBlocked={terminalBlocked}
                actions={messageActions}
              />
            ))}
            </ImageBaseContext.Provider>
            </>
          )}
          </div>
        </div>
        {thread && messages.length > 0 && !loadingThread && (transcriptPosition.hasEarlier || transcriptPosition.hasLater) && (
          <div
            onPointerEnter={(e) => {
              if (e.pointerType !== 'mouse') return
              jumpsHovered.current = true
              holdTranscriptJumps(null)
            }}
            onPointerLeave={(e) => {
              if (e.pointerType !== 'mouse') return
              jumpsHovered.current = false
              holdTranscriptJumps(850)
            }}
            // Fades instead of vanishing; visibility flips only after the fade-out, so the buttons
            // stay tappable while fading and are unfocusable once gone.
            className={`absolute top-1/2 left-1/2 z-10 grid -translate-1/2 grid-cols-2 gap-1 rounded-xl border border-slate-700/35 bg-slate-950/45 p-0.5 shadow-sm transition-[opacity,visibility] motion-reduce:transition-none @chat:inset-auto @chat:right-3 @chat:bottom-2 @chat:translate-0 @chat:border-slate-700 @chat:bg-slate-950 @chat:shadow-lg ${
              showTranscriptJumps ? 'visible opacity-100 duration-150' : 'invisible opacity-0 duration-500'
            }`}
          >
            <button
              type="button"
              aria-label="Jump to top"
              title="Jump to top"
              onClick={() => jumpTranscript('top', true)}
              disabled={!transcriptPosition.hasEarlier}
              className={`grid size-11 place-items-center rounded-lg text-slate-100 enabled:hover:bg-slate-800/35 disabled:opacity-35 @chat:text-slate-300 @chat:enabled:hover:bg-slate-800 ${FOCUS_RING}`}
            >
              <ArrowUpToLine className="size-5" />
            </button>
            <button
              type="button"
              aria-label="Previous message from you"
              title="Previous message from you"
              onClick={() => jumpMyMessage('prev')}
              disabled={!transcriptPosition.hasPrevMine}
              className={`grid size-11 place-items-center rounded-lg text-slate-100 enabled:hover:bg-slate-800/35 disabled:opacity-35 @chat:text-slate-300 @chat:enabled:hover:bg-slate-800 ${FOCUS_RING}`}
            >
              <ChevronUp className="size-5" />
            </button>
            <button
              type="button"
              aria-label="Jump to bottom"
              title="Jump to bottom"
              onClick={() => jumpTranscript('bottom', true)}
              disabled={!transcriptPosition.hasLater}
              className={`grid size-11 place-items-center rounded-lg text-slate-100 enabled:hover:bg-slate-800/35 disabled:opacity-35 @chat:text-slate-300 @chat:enabled:hover:bg-slate-800 ${FOCUS_RING}`}
            >
              <ArrowDownToLine className="size-5" />
            </button>
            <button
              type="button"
              aria-label="Next message from you"
              title="Next message from you (the end after your last one)"
              onClick={() => jumpMyMessage('next')}
              disabled={!transcriptPosition.hasNextMine}
              className={`grid size-11 place-items-center rounded-lg text-slate-100 enabled:hover:bg-slate-800/35 disabled:opacity-35 @chat:text-slate-300 @chat:enabled:hover:bg-slate-800 ${FOCUS_RING}`}
            >
              <ChevronDown className="size-5" />
            </button>
          </div>
        )}
        </div>

        {/* Composer */}
        {thread && (
          <div className="shrink-0 p-2 @chat:p-3 border-t border-slate-800/80 bg-slate-900/70 space-y-2">
            {pendingImages.length > 0 && (
              <div className="flex flex-wrap gap-2" aria-label="Images to send">
                {pendingImages.map((p) => (
                  <div key={p.id} className="relative size-16 rounded-lg border border-slate-700 bg-slate-950">
                    <img src={p.preview} alt="" className="size-full rounded-lg object-cover" />
                    {p.path === null && (
                      <span className="absolute inset-0 grid place-items-center rounded-lg bg-slate-950/60">
                        <Loader2 className="size-4 animate-spin text-cyan-300" aria-label="Uploading" />
                      </span>
                    )}
                    <button
                      type="button"
                      onClick={() => removeImage(p.id)}
                      aria-label="Remove image"
                      title="Remove image"
                      className={`absolute -right-2 -top-2 grid size-7 place-items-center rounded-full border border-slate-600 bg-slate-900 text-slate-200 hover:bg-slate-800 ${FOCUS_RING}`}
                    >
                      <X className="size-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            )}
            {/* Composer toolbar: attached context chips + Model / Effort / Permission selectors.
                On phones it folds behind the single options button next to the input. */}
            <div
              id={`${uid}-chat-composer-options`}
              className={`${composerOptionsOpen ? 'flex' : 'hidden'} @chat:flex flex-wrap items-center justify-between gap-2 relative`}
            >
              <div className="flex flex-wrap items-center gap-1.5">
                {pastedRefCount > 0 && (
                  <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/15 border border-emerald-500/35 px-2.5 py-0.5 text-[11px] text-emerald-300">
                    <Link2 className="h-3 w-3" />
                    {pastedRefCount} pasted @ref will auto-expand on send
                  </span>
                )}

                {attachedContextIds.map((cid) => {
                  const refThread = threads.find((t) => t.id === cid)
                  return (
                    <span
                      key={cid}
                      className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] ${
                        HARNESS_BADGE[refThread?.harness_id ?? ''] ?? 'bg-slate-800 text-slate-300 border-slate-700'
                      }`}
                    >
                      <HarnessIcon harness={refThread?.harness_id ?? 'thread'} className="h-2.5 w-2.5" />
                      <span className="font-mono uppercase text-[10px]">
                        @{shortHarnessLabel(refThread?.harness_id ?? 'thread')}
                      </span>
                      <span className="max-w-[160px] truncate">{refThread?.title ?? cid}</span>
                      <button
                        onClick={() => setAttachedContextIds((prev) => prev.filter((x) => x !== cid))}
                        className="hover:text-white"
                      >
                        <X className="h-3 w-3" />
                      </button>
                    </span>
                  )
                })}
              </div>

              {/* Model, Effort & Permission Mode controls */}
              <div className="flex flex-wrap items-center gap-1.5">
                {customModelMode ? (
                  <div className="inline-flex items-center gap-1">
                    <input
                      autoFocus
                      name="custom-model-override"
                      autoComplete="off"
                      data-1p-ignore="true"
                      data-lpignore="true"
                      data-form-type="other"
                      value={customModelDraft}
                      onChange={(e) => setCustomModelDraft(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') {
                          setCustomModelMode(false)
                          updateActiveThreadSettings({ model: customModelDraft.trim() || '' })
                        } else if (e.key === 'Escape') {
                          setCustomModelMode(false)
                        }
                      }}
                      placeholder="provider/model or alias"
                      className="w-40 rounded-md bg-slate-950 border border-cyan-500/60 px-2 py-1 text-[11px] font-mono text-slate-100 focus:outline-none"
                    />
                    <button
                      onClick={() => {
                        setCustomModelMode(false)
                        updateActiveThreadSettings({ model: customModelDraft.trim() || '' })
                      }}
                      className="rounded bg-slate-800 hover:bg-slate-700 p-1 text-emerald-400"
                      title="Apply custom model"
                    >
                      <Check className="h-3 w-3" />
                    </button>
                    <button
                      onClick={() => setCustomModelMode(false)}
                      className="rounded bg-slate-800 hover:bg-slate-700 p-1 text-slate-400"
                      title="Cancel"
                    >
                      <X className="h-3 w-3" />
                    </button>
                  </div>
                ) : (
                  <label className="inline-flex items-center gap-1 rounded-md bg-slate-950 border border-slate-800 px-1.5 py-0.5 text-[11px] text-slate-300">
                    <Cpu className="h-3 w-3 text-cyan-400 shrink-0" />
                    <select
                      aria-label="Model selector"
                      value={thread.model || ''}
                      onChange={(e) => {
                        if (e.target.value === '__custom__') {
                          setCustomModelDraft(thread.model || '')
                          setCustomModelMode(true)
                          return
                        }
                        updateActiveThreadSettings({ model: e.target.value })
                      }}
                      title="Model override for this thread (applies to the next turn and the terminal)"
                      className="bg-transparent text-[11px] font-medium text-slate-200 focus:outline-none max-w-[160px] truncate cursor-pointer"
                    >
                      <option value="">Model: Default</option>
                      {thread.model &&
                        !(modelCatalog[thread.harness_id] ?? []).some((opt) => opt.id === thread.model) && (
                          <option value={thread.model}>{thread.model}</option>
                        )}
                      {(modelCatalog[thread.harness_id] ?? []).map((opt) => (
                        <option key={opt.id} value={opt.id}>
                          {opt.label}
                        </option>
                      ))}
                      <option value="__custom__">Custom model...</option>
                    </select>
                  </label>
                )}

                <label className="inline-flex items-center gap-1 rounded-md bg-slate-950 border border-slate-800 px-1.5 py-0.5 text-[11px] text-slate-300">
                  <Gauge className="h-3 w-3 text-cyan-400 shrink-0" />
                  <select
                    aria-label="Effort selector"
                    value={thread.effort || ''}
                    onChange={(e) => updateActiveThreadSettings({ effort: e.target.value })}
                    title="Reasoning effort level for this thread"
                    className="bg-transparent text-[11px] font-medium text-slate-200 focus:outline-none cursor-pointer"
                  >
                    <option value="">Effort: Default</option>
                    <option value="low">Effort: Low</option>
                    <option value="medium">Effort: Medium</option>
                    <option value="high">Effort: High</option>
                    <option value="xhigh">Effort: XHigh</option>
                    <option value="max">Effort: Max</option>
                  </select>
                </label>

                <label
                  className={`inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-[11px] ${
                    thread.permission_mode === 'bypass'
                      ? 'bg-amber-500/10 border-amber-500/40 text-amber-200'
                      : 'bg-slate-950 border-slate-800 text-slate-300'
                  }`}
                >
                  <Shield className={`h-3 w-3 shrink-0 ${thread.permission_mode === 'bypass' ? 'text-amber-300' : 'text-cyan-400'}`} />
                  <select
                    aria-label="Permission mode selector"
                    value={thread.permission_mode || 'auto'}
                    onChange={(e) => updateActiveThreadSettings({ permission_mode: e.target.value })}
                    title="Permission mode applied to both the chat and the terminal (Bypass = --dangerously-skip-permissions / --yolo)"
                    className="bg-transparent text-[11px] font-medium text-inherit focus:outline-none cursor-pointer"
                  >
                    <option value="auto">Perm: Auto</option>
                    <option value="acceptEdits">Perm: Accept Edits</option>
                    <option value="plan">Perm: Plan (RO)</option>
                    <option value="bypass">Perm: Bypass (Skip Perms)</option>
                  </select>
                </label>
              </div>

            </div>

            {terminalDialog !== null && thread && (
              <TerminalDialogCard
                harnessLabel={shortHarnessLabel(thread.harness_id)}
                summary={terminalDialog}
                onOpenTerminal={() => void openTerminalView()}
              />
            )}
            <div className="relative flex items-end gap-2">
              {mention && (
                <div
                  id={`${uid}-chat-mention-picker`}
                  role="listbox"
                  aria-label="Attach another thread as context"
                  className="absolute bottom-full left-0 z-30 mb-2 w-80 max-w-[calc(100vw-24px)] space-y-0.5 rounded-xl border border-slate-700 bg-slate-950 p-1.5 shadow-2xl"
                >
                  <div className="flex items-center gap-1 px-2 py-1 text-[10px] font-semibold uppercase tracking-wider text-slate-400">
                    <AtSign className="h-3 w-3 text-cyan-400" />
                    Attach a thread as context
                  </div>
                  {mentionMatches.length === 0 ? (
                    <div className="px-2 py-1.5 text-xs text-slate-500">
                      {mention.query ? `No threads match "${mention.query}".` : 'No other threads yet.'} Press Esc to
                      keep typing normally.
                    </div>
                  ) : (
                    // Shared columns: the badge column fits the widest badge (badges stay compact),
                    // so every title starts at the same x.
                    <div className="grid grid-cols-[auto_minmax(0,1fr)_auto] gap-y-0.5">
                    {mentionMatches.map((t, i) => (
                      <button
                        key={t.id}
                        type="button"
                        role="option"
                        aria-selected={i === mentionIndex}
                        onMouseDown={(e) => e.preventDefault()}
                        onMouseEnter={() => setMentionIndex(i)}
                        onClick={() => pickMention(t.id)}
                        className={`col-span-3 grid grid-cols-subgrid items-center gap-x-2 rounded-lg px-2 py-1.5 text-left text-xs ${
                          i === mentionIndex ? 'bg-slate-800 text-white' : 'text-slate-200 hover:bg-slate-800/70'
                        }`}
                      >
                        <span
                          className={`inline-flex items-center gap-1 justify-self-start rounded border px-1.5 py-0.5 text-[10px] font-medium uppercase ${
                            HARNESS_BADGE[t.harness_id] ?? 'bg-slate-800 text-slate-300 border-slate-700'
                          }`}
                        >
                          <HarnessIcon harness={t.harness_id} className="h-2.5 w-2.5" />
                          {shortHarnessLabel(t.harness_id)}
                        </span>
                        <span className="truncate">{t.title}</span>
                        <span className="font-mono text-[10px] text-slate-500">{t.id.slice(0, 6)}</span>
                      </button>
                    ))}
                    </div>
                  )}
                  <div className="hidden px-2 pt-1 text-[10px] text-slate-500 @chat:block">
                    ↑↓ to choose · Enter or Tab to attach · Esc to close
                  </div>
                </div>
              )}
              <button
                onClick={() => setComposerOptionsOpen((v) => !v)}
                className={`@chat:hidden relative inline-flex h-[44px] w-11 shrink-0 items-center justify-center rounded-xl border ${
                  composerOptionsOpen
                    ? 'border-cyan-500/60 bg-cyan-500/15 text-cyan-200'
                    : 'border-slate-800 bg-slate-950 text-slate-300'
                } ${FOCUS_RING}`}
                aria-label={composerOptionsOpen ? 'Hide message options' : 'Message options: context, model, effort, permissions'}
                aria-expanded={composerOptionsOpen}
                aria-controls={`${uid}-chat-composer-options`}
              >
                <SlidersHorizontal className="h-4 w-4" />
                {composerOptionCount > 0 && (
                  <span className="absolute -right-1 -top-1 rounded-full bg-cyan-400 px-1 text-[10px] font-semibold tabular-nums text-slate-950">
                    {composerOptionCount}
                  </span>
                )}
              </button>
              <input
                ref={imageInputRef}
                type="file"
                accept={IMAGE_ACCEPT}
                multiple
                hidden
                onChange={(e) => {
                  addImages(Array.from(e.target.files ?? []))
                  e.target.value = ''
                }}
              />
              <button
                type="button"
                onClick={() => imageInputRef.current?.click()}
                disabled={!wsReady}
                aria-label="Attach images"
                title="Attach images (or paste / drop them here)"
                className={`inline-flex h-[44px] w-11 shrink-0 items-center justify-center rounded-xl border border-slate-800 bg-slate-950 text-slate-300 hover:bg-slate-900 disabled:opacity-60 ${FOCUS_RING}`}
              >
                <ImagePlus className="h-4 w-4" />
              </button>
              <textarea
                rows={2}
                name="agent-chat-message"
                aria-label="Agent chat message"
                autoComplete="off"
                data-1p-ignore="true"
                data-lpignore="true"
                data-bwignore="true"
                data-form-type="other"
                ref={composerRef}
                value={prompt}
                // Read-only while dictating, because each partial transcript rewrites the
                // dictated run and would overwrite anything typed into it. Sending is not
                // blocked: Enter and the Send button both end the recording and send.
                readOnly={dictating}
                onChange={(e) => {
                  setPrompt(e.target.value)
                  updateMention(e.target.value, e.target.selectionStart)
                }}
                onSelect={(e) => updateMention(e.currentTarget.value, e.currentTarget.selectionStart)}
                onBlur={() => setMention(null)}
                onPaste={(e) => {
                  // Office apps put a picture of copied text beside the text: prefer the text.
                  const files = imageFiles(e.clipboardData)
                  if (files.length === 0 || e.clipboardData.getData('text/plain')) return
                  e.preventDefault()
                  addImages(files)
                }}
                aria-controls={mention ? `${uid}-chat-mention-picker` : undefined}
                aria-expanded={Boolean(mention)}
                onKeyDown={(e) => {
                  if (mention && !e.nativeEvent.isComposing) {
                    if (e.key === 'Escape') {
                      e.preventDefault()
                      setMention(null)
                      return
                    }
                    if (mentionMatches.length === 0) {
                      // Nothing to attach: Enter does nothing (never sends a half-typed @), Esc closes.
                      if ((e.key === 'Enter' && !e.shiftKey) || e.key === 'Tab') {
                        e.preventDefault()
                        return
                      }
                    } else {
                      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                        e.preventDefault()
                        const n = mentionMatches.length
                        setMentionIndex((i) => (e.key === 'ArrowDown' ? (i + 1) % n : (i - 1 + n) % n))
                        return
                      }
                      if ((e.key === 'Enter' && !e.shiftKey) || e.key === 'Tab') {
                        e.preventDefault()
                        pickMention(mentionMatches[Math.min(mentionIndex, mentionMatches.length - 1)].id)
                        return
                      }
                    }
                  }
                  if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing && !window.matchMedia('(pointer: coarse)').matches) {
                    e.preventDefault()
                    sendPrompt()
                  }
                }}
                placeholder={
                  wsReady
                    ? `Message ${thread.harness_id}… (type @ to attach another thread)`
                    : 'Connecting to chat stream...'
                }
                disabled={!wsReady}
                className="min-w-0 flex-1 resize-none rounded-xl bg-slate-950 border border-slate-800 px-3 py-2 text-base md:text-sm text-slate-100 placeholder:text-slate-500 focus:outline-none focus:border-cyan-500 disabled:opacity-60"
              />
              <button
                onClick={toggleDictation}
                disabled={!wsReady}
                aria-label={dictation.state === 'recording' ? 'Stop dictation' : dictating ? 'Cancel dictation' : 'Dictate message'}
                title={
                  dictation.error ??
                  (dictation.state === 'recording'
                    ? dictation.modelReady
                      ? 'Recording. Click to finish, or Send to finish and send. Stops itself after 10 s of silence'
                      : 'Recording; text appears once the speech model has loaded'
                    : dictating ? 'Finishing (click to cancel)' : 'Dictate')
                }
                className={`inline-flex h-[44px] w-11 shrink-0 items-center justify-center rounded-xl border disabled:opacity-40 ${
                  dictation.state === 'recording'
                    ? 'border-rose-400 bg-rose-600/40 text-rose-50 shadow-[0_0_0_3px_rgba(244,63,94,0.18)]'
                    : dictation.error
                      ? 'border-amber-500/50 bg-slate-950 text-amber-300'
                      : 'border-slate-800 bg-slate-950 text-slate-300'
                } ${FOCUS_RING}`}
              >
                {dictating && !(dictation.state === 'recording' && dictation.modelReady) ? (
                  <Loader2 className="h-4 w-4 animate-spin" />
                ) : (
                  // Always a microphone, never a stop square: the button next to it stops the
                  // agent, and two identical squares side by side is what caused the confusion.
                  <Mic className={`h-4 w-4 ${dictation.state === 'recording' ? 'animate-pulse' : ''}`} />
                )}
              </button>
              {running && (
                <button
                  aria-label="Stop"
                  onClick={cancelTurn}
                  title="Stop the current turn (messages you sent after it still go through)"
                  className="inline-flex items-center gap-1.5 rounded-xl bg-rose-500/20 hover:bg-rose-500/30 border border-rose-500/40 px-3.5 @chat:px-4 py-2.5 text-xs font-semibold text-rose-200 h-[44px]"
                >
                  <Square className="h-4 w-4 @chat:h-3.5 @chat:w-3.5" />
                  <span className="hidden @chat:inline">Stop</span>
                </button>
              )}
              {(!running || prompt.trim() || pendingImages.length > 0) && (
                <button
                  aria-label="Send"
                  disabled={!canSend}
                  onClick={sendPrompt}
                  title={
                    imagesUploading
                      ? 'Uploading images…'
                      : running
                        ? 'Send now: the agent picks it up after its current turn'
                        : undefined
                  }
                  className="inline-flex items-center gap-1.5 rounded-xl bg-cyan-500 hover:bg-cyan-400 text-slate-950 px-3.5 @chat:px-4 py-2.5 text-xs font-semibold h-[44px] disabled:opacity-40 transition-colors"
                >
                  <Send className="h-4 w-4 @chat:h-3.5 @chat:w-3.5" />
                  <span className="hidden @chat:inline">Send</span>
                </button>
              )}
            </div>
          </div>
        )}
        </>
        )}
      </div>
      )}
    </div>
  )
})
