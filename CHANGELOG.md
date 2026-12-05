# Changelog

All notable changes to the Agent Ops Dashboard. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.3.10] - 2026-12-05

### Added
- **Voice dictation & read-aloud (partial voice support).**
  - **Dictation (`Qwen3-ASR 1.7B` on AMD ROCm):** Composer mic button dictates live at the caret
    without auto-sending, biased with thread context and a personal glossary (`glossary.txt`), and
    auto-stops after 10 s of silence. Send/Enter works mid-recording and cancels dictation cleanly.
  - **Read-aloud (`Kokoro-82M` on CPU default / `Qwen3-TTS 0.6B` on CUDA):** Listen button on
    assistant replies plays gap-free sentence/clause chunks over Web Audio, starting within ~300 ms
    once warm.
  - **Voice tab (`Dictation` / `Read aloud`):** Manage glossary, record/score context variants, and
    tune/audition voices and engine knobs in `Voice Lab` (`Default voice` + `Try it out`).
  - Both model servers run opt-in, loopback-only, and idle-exit; `scripts/install-voice.sh`
    installs the optional venvs and models (degrading to `not_installed` without it).
- **Collapsed desktop top bar with browser-style tabs & temporary slide-over sidebar.** When the
  sidebar is hidden, the top bar shows an icon-only slide-over trigger, a fixed-width page/section
  dropdown, stable MRU-opened browser tabs (keeping visited tabs mounted across switches with no
  reload), and a compact grouped comment control.
- **Agent spawning (`spawn_agent`).** Threads granted `can_spawn_agents` can spawn new live/tmux
  child threads of any harness via `POST /api/agents/spawn`, `shared-brain spawn`, or the MCP
  `spawn_agent` tool (with rate limits and no IAM escalation).
- **Skip permissions & per-thread drafts.** `Skip permissions` toggle when launching agent CLIs or
  creating threads, `Perm: Bypass` live settings sync, auto-growing chat composer, and
  per-thread `localStorage` draft persistence.
- **ErrorBoundary wrapper** around `<App />` so render/HMR errors show a reload card instead of a
  blank black screen.

### Changed
- **Agent-to-agent messages in chat** now render as their own collapsed-by-default violet event
  banners (expandable on click, with clickable sender thread link) rather than user chat bubbles.
- **Smooth drawer & chat sidebar animations** (`330ms` slide + gradual backdrop blur on the
  navigation drawer; GPU-composited `transform` slide on Unified Chat's thread list).
- **Server restart recovery** removes the obsolete "click Sync" hint and auto-heals interrupted
  replies from the native transcript on reconnect.
- **Tmux input-box parser** handles multi-line or boxed bottom-bar agent/task listings in `agy`
  and `claude`.

## [0.3.9] - 2026-12-05

### Added
- **Images in chat replies.** `![](…)` with an absolute, `file://` or workspace-relative path
  shows a thumbnail, and so does any `file://` link to an image, including bare `file:///…` URLs,
  which are now links. Thumbnails have a fixed height so loading never moves the transcript; a
  click opens full size, with Files and new-tab buttons. Local images go through the file
  manager's credential blocklist, and a missing or blocked one says why. Remote images load only
  when clicked, so a reply can't make the browser contact another server by itself.
- **Send images.** Paste, drop or pick up to 10 per message (PNG, JPEG, GIF, WebP; 20 MB each).
  Other formats the browser can read (HEIC on Apple devices) and pictures over 4 MB become JPEG.
  They are stored under `<data dir>/uploads` and named in the message as
  `[Attached image: /path]`, which the chat shows as the picture, also after a transcript
  re-read. Codex and OpenCode get the image itself; the terminal-hosted agents open the path, and
  Claude sessions start with a read-only allow rule for that folder.
- **Full-page standalone artifact viewer.** Artifacts can now be opened full screen in their own
  browser tab via `/api/artifacts/<id>/render` (and `/versions/<v>/render`) with local CSS/JS
  inlined, `Cache-Control: no-store`, and an HTTP `Content-Security-Policy` (`sandbox allow-scripts`,
  no `allow-same-origin`, `connect-src 'none'`).

### Changed
- **Collapsible Artifacts sidebar.** The Artifacts list panel can be collapsed on both desktop and
  mobile (saved in `localStorage`) and reopened from the workspace header.
- **Prominent context compaction banner.** Chat compaction dividers now render as a high-contrast
  amber pill with larger typography and token-reduction counts readable in both dark and light
  themes.
- **Agent-to-agent messaging hop limit disabled by default.** `MAX_HOPS` defaults to `None`
  (rate limits remain active).
- **Live e2e tests:** answer the Claude trust prompt automatically and detect hosted TUIs by
  process tree.

## [0.3.8] - 2026-11-30

### Added
- **Runs on macOS (experimental).** The backend test suite passes on an Apple Silicon Mac; real
  agent sessions have not been tested there yet. Process inspection goes through
  `app/procinfo.py` (Linux still reads /proc; macOS uses psutil, ps and lsof), and Codex/OpenCode
  servers are hosted as detached sessions (`app/detached.py`) where there is no systemd. Telemetry shows Apple GPUs and APFS volumes and
  finds the Tailscale app. Not on macOS yet: temperatures and GPU power, and the Desktop tab
  (GNOME only).
- **References show as links.** A user message's `@ref(...)` shows as a chip with the
  referenced thread's title and message id, and clicking it opens that thread. The context the
  dashboard injected for the agent (`<shared_context_handoff>`, a fork's
  `<forked_conversation_history>`) is no longer shown; it came back as a giant block whenever the
  native transcript resynced. Threads attached whole show as chips too. Claude Code's
  `<pasted_content>` tags are hidden in these messages. Stored text is unchanged.
- **Context compaction is labelled.** Claude Code writes its compaction summary as a `user`
  record flagged `isCompactSummary`. The dashboard now imports it as a `system` message with the
  trigger and token counts from the preceding `compact_boundary` record. Chat shows a collapsed
  divider ("Context compacted · automatic · 479k → 19k tokens") that expands to the summary;
  Shared Brain labels it "written by the harness, not by the user" and `--role system` finds it.
  The live tmux engine no longer treats a mid-turn summary as a prompt. Messages gain a `meta_json` column.
- **Working indicator in chat.** While an agent's turn runs, a line under its reply shows a
  cycling glyph, a rotating verb ("Inventing…", "Pondering…") with a light sweep, and the elapsed
  time, or "Waiting for your answer…" when a permission card is open. The glyphs avoid
  characters with an emoji form (iOS drew ✳ as a green emoji tile). It replaces the old
  "Thinking..." pill, which only showed before the first words arrived. Reduced motion stops the animation.
- **Remote shared-brain MCP.** Agents on your other tailnet machines can use the
  shared-brain tools over HTTP at `/mcp` (MCP Streamable HTTP, JSON responses).
  - Each remote agent needs its own bearer token, created and revoked under Credentials >
    Remote access. Only a hash is stored, and the token is shown once.
    A "Connect an agent" guide gives the exact commands for Claude Code, Codex and
    Antigravity (and a JSON config for other clients), with the tailnet address filled in.
  - `read` tokens can search and read threads, messages and memories.
  - `write` tokens can also save memories and message local agents. These messages are
    labelled "remote · <name>", rate-limited per token, and can only be followed by the
    token that sent them.
  - Cross-origin browser requests are refused.
- **Artifacts tab** (built by Antigravity): versioned HTML / SVG pages that agents and you
  can create and edit.
  - Every save is a new immutable version, and an edit made against an older version is
    refused instead of overwriting newer work. Restore copies an old version forward as a new
    one.
  - Live preview in a sandboxed frame with phone / tablet / desktop sizes and a console,
    a multi-file editor, and a diff between versions.
  - "Save Artifact" on HTML / SVG code blocks in chat, and shared-brain MCP tools
    (`list_artifacts`, `get_artifact`, `create_artifact`, `update_artifact`; the last two
    need a write token when used remotely).
  - Previews cannot make network requests or reach the dashboard: no same-origin access,
    and a Content-Security-Policy blocks fetch, WebSockets, frames and form posts. Artifacts
    inline their scripts and styles (https images and fonts still load).
- **Typeface: Google Sans Flex** for the interface and **Google Sans Code** for code, IDs and
  paths (both SIL Open Font License). Self-hosted Latin / Latin Extended / Symbols subsets
  (about 85 KB for a typical page), so every device looks the same and nothing is fetched
  from Google. Terminals keep their monospace fonts: Google Sans Code has no box-drawing
  characters, which agent TUIs use for their borders.
- **Text size on phones and tablets:** Compact (as before: chat 14px), Comfortable (16px)
  and Large (18px), picked with the "A A A" control in the sidebar's theme area. Only text
  grows (labels, tool rows, inputs and the terminal too), so the layout keeps its width.
  Shown and applied on touch screens only; desktop is unchanged.
- **Session cleanup** (System Health > Session cleanup): every tmux session with its idle
  time, creation time, what runs in it, whether it is attached, its chat thread, and the
  memory its whole process tree holds (RAM + swap, proportional so shared libraries are
  not counted twice).
  - Sort by memory, idle time or name. "End all idle > N hours" or "End selected", with a
    confirmation that lists each session and the memory it frees.
  - Attached sessions, sessions you named yourself (including renamed dashboard sessions)
    and agents mid-turn are protected: never picked automatically, ended only when you
    select them. A session running the dashboard backend can never be ended here.
  - Ending an agent's session keeps its chat thread; the agent resumes on its next message.
- **Files tab: a commander-style file manager.**
  - Two panels with keyboard control: arrows, Enter, Backspace, Tab switches panel,
    Space/Insert select, and F2 rename, F3 view, F4 edit, F5 copy, F6 move,
    F7 new folder, F8 Trash, Shift+F8 permanent delete.
  - Copy a file's name or full path with one click (Ctrl+Shift+N / Ctrl+Shift+C).
  - "Shell here" opens a terminal in the folder; "Agent here" starts an agent chat with
    the folder as its workspace.
  - Text viewer and editor that refuses to overwrite a file changed on disk since you
    opened it; image preview; download; upload by button or drag and drop.
  - Browses the whole filesystem but only changes files inside your home folder.
    Credential locations (SSH/GPG keys, cloud and harness auth files, browser profiles,
    keyrings, the dashboard's own secrets, /proc) are always blocked, including through
    symlinks. Deletes go to the desktop Trash unless you choose permanent delete.
  - `file://` links in chat messages (agents link the files they touched) open in Files:
    the folder in the active panel with the cursor on the file.
  - The panels fill the page, with a shell panel underneath (Ctrl+O, as in Midnight
    Commander) that follows the active panel's folder whenever the shell is idle at its
    prompt. Ctrl+O inside the shell goes back to the panels.

### Changed
- **Chat and Terminal only offer installed agents.** New thread, Fork, the thread filters, Resume
  and Terminal's new-session buttons leave out harnesses that aren't installed. Existing threads of
  such a harness stay listed under All.
- **Message ids no longer change when a transcript is re-read.** Each harness's own record id is
  stored with the message (`native_key`): Claude record uuid, Hermes row id, OpenCode message id,
  Antigravity step index, Codex item/turn id. Re-imports match on it first, so a message keeps its
  id (and `@ref` links keep working) even if its role or text is parsed differently. Text matching
  remains the fallback for old rows and for Codex rollouts written before Codex recorded ids.
- **Removed the chat's Sync button.** The transcript is already re-read automatically: while a
  thread is open, on reconnect, and when you return from Terminal view.
- **The sidebar is a tree.** Page sections are listed under their page instead of as
  tabs inside it, and each has its own address:
  - Shared Brain: Memory Pool, Skills Registry, Context & MCP (`/brain/skills`, …)
  - Credentials: Agents, Remote access (`/harnesses/remote`)
  - Docker: Containers, Images, Volumes (`/docker/images`, …)
- Shared Brain > Context & MCP: the Local MCP Server panel spans the full width under the
  thread index.
- **A narrow chat pane uses the phone layout.** Header actions go under the hamburger and
  the composer's model / effort / permission options fold away whenever the thread pane
  itself is narrower than 40rem (split panes, the thread list beside a small window), not
  only on phone-sized screens.

### Fixed
- **Chat jumped to the top on iPhone.** iOS Safari sometimes reports a negative visual-viewport
  height (-116 was logged). It was copied into `--dashboard-height`, which made the shell's height
  invalid. The chat then grew to its full length (94,233 px), stopped scrolling inside itself and
  reset to the top. Implausible heights now fall back to `100dvh`.
- Multi-line messages to a hosted agent arrive as one message even when its terminal has
  bracketed paste switched off at that moment. Before, tmux pasted each newline as Enter:
  seen with Antigravity, which got only the first line, and the rest stayed in its input
  box. The engine now waits for bracketed paste, then falls back to typing the message
  with Ctrl-J between lines (Hermes, where Ctrl-J submits, gets a clear error instead).
- **Long threads open much faster.** Opening XCL (207 messages, 1,532 tool calls): 1.2 s → 0.4 s
  on desktop, about 11 s → 0.8 s on a phone-speed CPU.
  - Only the latest 40 messages are rendered at first; scrolling up renders earlier ones
    (40 at a time, without moving what you are reading), or use "Show earlier" / "Show all".
    "Jump to top" and "Previous message from you" reach into the earlier part.
  - A reply with four or more tool calls shows them as one row ("69 tool calls · Bash ×64 ·
    Monitor ×3 …", with an error count) that expands, 50 calls at a time. While the reply
    is streaming, its latest three calls stay visible under the row.
  - Each message only re-renders when it changes. Before, typing in the composer or any
    snapshot from the server re-rendered the whole transcript, and opening a thread built it
    two or three times.
- **The chat no longer jumps to the very top while you read** (Safari, so every iPhone
  browser). When an agent works in its terminal, the dashboard refreshes the thread from
  the agent's transcript, and each refresh gave every message a new id. The chat then
  rebuilt all of them and Safari, which has no scroll anchoring, reset the scroll to 0.
  Message ids are now kept across refreshes, which also keeps message references
  (`@ref(thread=…, msg=…)`) valid. The chat also restores your place after a refresh
  re-render. If a jump still happens, the chat sends a diagnostic trail to
  `client-debug.log` in the data folder.
- Opening a thread always shows its latest message. Before, a long thread could open at the
  top: the one-time jump to the bottom ran before late content (Markdown, code, diagrams)
  had laid out, or while the conversation was still hidden behind the phone thread list.

### Security
- WebSocket endpoints (terminal, chat, Docker logs, telemetry) refuse connections from other
  origins. Browsers do not apply CORS to WebSockets, so before this a page from another site,
  or a sandboxed iframe, could open a terminal socket and type into a shell. Allowed: the
  dashboard's own host, loopback, this machine's exact tailnet name, and non-browser clients.
- **The file manager blocks more credential locations.** `~/.claude.json` on every platform; on
  macOS also Keychains, browser profiles, Mail and Messages, matched without regard to case
  (macOS file systems are case-insensitive).

## [0.3.7] - 2026-11-29

### Added
- **Send while the agent works.** The composer never locks during a turn. A message
  sent mid-turn is shown as "Queued" and never interrupts the running turn:
  - Claude Code, Hermes and Antigravity receive it immediately and queue it in their own CLI.
  - Codex and OpenCode receive it from the backend when the current turn ends.
  - Each reply lands in its own bubble. When Claude Code answers several queued
    messages in one turn, the empty bubbles are removed.
- **Split panes:** show several threads side by side or stacked.
- **Chat | Terminal switch** inside each thread. Agent terminal dialogs (trust prompts,
  permissions) show in the chat with a button to answer them in the terminal.
- **Transcript navigation:** jump to your previous / next message, animated jumps,
  and jump buttons that fade in and out.
- **Desktop tab:** opens a separate GNOME session through a loopback-only Guacamole
  gateway published by Tailscale Serve (`scripts/desktop/`).
- New threads accept agent messages by default.
- This changelog.

### Changed
- **Legacy engine deprecated.** New and forked threads always use the live engine, and
  the API refuses to create legacy threads or switch a thread back to legacy. Existing
  legacy threads keep working; their header has a "Switch to Live" button.
- **Stop ends only the current turn.** Queued messages still run, as in the CLIs. A
  stopped turn is marked cancelled.
- The nav item "Agents & Auth" is now "Credentials".
- Thread cards are more compact (title and workspace, with a coloured harness chip).
- The harness filter pills use each harness's colour.
- Messages no longer have robot / person avatars and use the full width.

### Fixed
- **Model, effort and permission changes reach running sessions.** Before, they never
  reached a running Claude Code, Antigravity or Hermes TUI. They are now applied before the next turn, while the agent is idle:
  - Claude Code and Antigravity restart on the same session with the new flags.
  - Hermes switches in place with `/model`, `/reasoning` and `/yolo`.
- Antigravity: Stop no longer leaves a queued message unsent in its input box.
- A busy TUI redrawing its input box no longer makes a mid-turn send fail as
  "showing a dialog".
- Forked threads keep syncing from their native transcript.

### Removed
- The web-UI-only message queue, which held one message at a time.
- The Legacy / Live engine choice when creating a thread.

### Security
- Removed hardcoded personal paths from the repository before publishing.

## [0.3.6] - 2026-11-29

### Added
- Hermes Agent as a fifth harness: tmux-hosted live engine, headless turns, resume,
  model discovery, Agents & Auth, shared-brain MCP and skills, agent messaging.
- Mobile-friendly chat: hamburger header, folded composer options, swipe thread
  actions, transcript jump controls, recognizable harness marks.
- Click the thread ID in the chat header to copy it. The inbox popover shows thread IDs
  and copies them.
- Type `@` in the composer to attach another thread as context (replaces the Attach
  Context button). Harnesses are colour-coded in the picker.

## [0.3.5] - 2026-11-29

### Added
- Cross-harness agent-to-agent messaging: `shared-brain send` / `wait-reply` / `agents`,
  MCP tools, an opt-in inbox per thread, hop and rate limits, inbox toggle and
  agent-message badges in Unified Chat.
- Codex MCP tool approvals shown as permission cards.
- Mobile usability pass: full-width chat and terminal, terminal keep-alive pool, stable
  session ordering, comment pins off by default, ping latency.

### Changed
- Relaxed Codex / Antigravity defaults for agent work.
- Python 3.13 pin; `dev.sh` hot-reloads only on `backend/app` changes.

## [0.3.0] - 2026-11-28

### Added
- Shared Brain: memory (FTS5), skills sync, handoff briefs, drag-and-drop context, a
  local MCP server and the `shared-brain` CLI. Copy Ref and Copy Ref + Context on messages.
- Live single-writer engines for every harness: Claude Code, Codex (app-server),
  OpenCode (`opencode serve`) and Antigravity, with permission prompts, session resume and
  terminal handoff.
- Persistent sessions hosted in tmux: agent TUIs and servers outlive backend reloads and
  restarts.
- Thread archive and inline rename; composer model, effort and permission selectors;
  message-level Fork.
- Mermaid diagrams in chat, terminal sessions grouped by harness, plain-text
  select/copy in the terminal, AMD GPU telemetry, URL routing.

## [0.2.0] - 2026-11-28

### Added
- Unified Chat with a SQLite thread store and four pluggable harnesses: Antigravity,
  Claude Code, Codex and OpenCode.
- GitHub-flavoured Markdown and KaTeX math in chat.
- UI Comment Mode with file-backed comment sets and threaded user / agent replies.
- Docker images and volumes, live tmux session renaming, fullscreen terminal.
- Near-black dark / light themes with green, orange, purple and cyan accents.

## [0.1.0] - 2026-11-28 (initial commit, not tagged)

### Added
- Phase 1 dashboard: FastAPI backend and React frontend, Docker management, system
  telemetry and a tmux-backed web terminal, served privately over Tailscale.
