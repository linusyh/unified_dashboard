import { Menu, MessageSquare, MessageSquarePlus } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { api, wsUrl } from './api/client'
import { ArtifactsView } from './components/ArtifactsView'
import { VoiceView } from './components/VoiceView'
import { BrainView } from './components/BrainView'
import { ChatView } from './components/ChatView'
import { CommentModeLayer } from './components/CommentModeLayer'
import { CommentsDrawer } from './components/CommentsDrawer'
import { DesktopCollapsedBar } from './components/DesktopCollapsedBar'
import { DesktopView } from './components/DesktopView'
import { FilesView } from './components/FilesView'
import { DockerView } from './components/DockerView'
import { HarnessesView } from './components/HarnessesView'
import { OverviewView } from './components/OverviewView'
import { NAV_ITEMS, Sidebar } from './components/Sidebar'
import { SessionCleanupView } from './components/SessionCleanupView'
import { SystemView } from './components/SystemView'
import { TerminalView } from './components/TerminalView'
import type {
  AccentColor,
  ChatThread,
  CommentSetDetail,
  CommentSetSummary,
  DockerListResponse,
  HarnessStatus,
  NavTab,
  SystemSnapshot,
  TailscaleStatus,
  ThemeMode,
  TmuxSession,
  UiComment,
} from './types/api'
import type { DomTargetInfo } from './utils/domCommentTarget'
import { OPEN_ARTIFACT_EVENT } from './utils/openArtifact'
import { OPEN_PATH_EVENT } from './utils/openPath'
import { savedTextSize, TEXT_SIZE_EVENT, TEXT_SIZE_KEY, type TextSize } from './utils/textSize'
import {
  buildPath,
  normalizeSection,
  parseRoute,
  type BrainSection,
  type CredentialsSection,
  type DockerSection,
} from './utils/route'

export default function App() {
  const viewportRef = useRef<HTMLDivElement>(null)
  // Navigation state is mirrored in the URL (see utils/route.ts) so reloads,
  // deep links and Back/Forward restore the same view.
  const [initialRoute] = useState(() => parseRoute(window.location.pathname))
  const [activeTab, setActiveTab] = useState<NavTab>(initialRoute.tab)
  // Section of a sectioned page (Brain, Docker, Credentials); null for other tabs.
  const [section, setSection] = useState<string | null>(initialRoute.section)
  const [desktopSidebarHidden, setDesktopSidebarHidden] = useState<boolean>(() => {
    return localStorage.getItem('aod-sidebar-hidden') === 'true'
  })
  const [recentTabs, setRecentTabs] = useState<NavTab[]>(() => {
    try {
      const raw = JSON.parse(localStorage.getItem('aod-recent-tabs') || '[]')
      const valid = Array.isArray(raw) ? raw.filter((t): t is NavTab => NAV_ITEMS.some((i) => i.id === t)) : []
      return valid.includes(initialRoute.tab) ? valid : [...valid, initialRoute.tab]
    } catch {
      return [initialRoute.tab]
    }
  })
  const [mountedTabs, setMountedTabs] = useState<NavTab[]>(() => [initialRoute.tab])
  const [desktopOverlayOpen, setDesktopOverlayOpen] = useState(false)
  const closeDesktopOverlay = useCallback(() => setDesktopOverlayOpen(false), [])
  const [mobileOpen, setMobileOpen] = useState(false)
  const closeMobileNavigation = useCallback(() => setMobileOpen(false), [])
  const [wsConnected, setWsConnected] = useState(false)

  const [snapshot, setSnapshot] = useState<SystemSnapshot | null>(null)
  const [cpuHistory, setCpuHistory] = useState<number[]>([])
  const [memHistory, setMemHistory] = useState<number[]>([])
  const [tailscale, setTailscale] = useState<TailscaleStatus | null>(null)
  const [docker, setDocker] = useState<DockerListResponse | null>(null)
  const [harnesses, setHarnesses] = useState<HarnessStatus[]>([])
  const [harnessesLoading, setHarnessesLoading] = useState(false)
  const [sessions, setSessions] = useState<TmuxSession[]>([])
  const [activeSession, setActiveSession] = useState<string | null>(initialRoute.session)
  // Session named by the URL (on load and on Back/Forward). Handed to TerminalView
  // as `initialSession`; it only selects it once it exists in the fetched list, so
  // an unknown name from the URL never attaches to (and creates) a tmux session.
  const [routeSession, setRouteSession] = useState<string | null>(initialRoute.session)
  const sessionsRef = useRef<TmuxSession[]>([])
  const [threads, setThreads] = useState<ChatThread[]>([])
  const [activeThreadId, setActiveThreadId] = useState<string | null>(initialRoute.threadId)
  const [activeArtifactId, setActiveArtifactId] = useState<string | null>(initialRoute.artifactId)
  const [chatListOpen, setChatListOpen] = useState(initialRoute.tab === 'chat' && !initialRoute.threadId)
  const [bannerError, setBannerError] = useState<string | null>(null)

  // Theme & Accent state (persisted in localStorage; neutral dark + green default)
  const [themeMode, setThemeMode] = useState<ThemeMode>(() => {
    const saved = localStorage.getItem('aod-theme-mode')
    return saved === 'light' || saved === 'dark' ? saved : 'dark'
  })
  const [accentColor, setAccentColor] = useState<AccentColor>(() => {
    const saved = localStorage.getItem('aod-accent-color')
    return saved === 'green' || saved === 'orange' || saved === 'purple' || saved === 'cyan' ? saved : 'green'
  })

  // Touch-screen text size (theme switcher; CSS in index.css applies it on touch screens only).
  const [textSize, setTextSize] = useState<TextSize>(savedTextSize)
  useEffect(() => {
    document.documentElement.dataset.textSize = textSize
    try {
      localStorage.setItem(TEXT_SIZE_KEY, textSize)
    } catch {
      /* ignore */
    }
    window.dispatchEvent(new Event(TEXT_SIZE_EVENT)) // open terminals pick up the new size
  }, [textSize])

  useEffect(() => {
    const root = document.documentElement
    root.dataset.theme = themeMode
    root.dataset.accent = accentColor
    root.classList.toggle('dark', themeMode === 'dark')
    localStorage.setItem('aod-theme-mode', themeMode)
    localStorage.setItem('aod-accent-color', accentColor)
  }, [themeMode, accentColor])

  useEffect(() => {
    localStorage.setItem('aod-sidebar-hidden', String(desktopSidebarHidden))
  }, [desktopSidebarHidden])

  useEffect(() => {
    setRecentTabs((prev) => (prev.includes(activeTab) ? prev : [...prev, activeTab]))
    setMountedTabs((prev) => (prev.includes(activeTab) ? prev : [...prev, activeTab]))
  }, [activeTab])

  useEffect(() => {
    try {
      localStorage.setItem('aod-recent-tabs', JSON.stringify(recentTabs))
    } catch {
      /* ignore */
    }
  }, [recentTabs])

  useEffect(() => {
    const shell = viewportRef.current
    const viewport = window.visualViewport
    if (!shell || !viewport) return

    // Mobile browsers may shrink only the visual viewport when the keyboard opens.
    // iOS Safari sometimes reports a bogus height mid-transition (-116 was logged). A negative
    // height is invalid CSS: the whole shell fell back to auto height, the chat stopped being a
    // scroll box and jumped to the top. Fall back to 100dvh for anything implausible.
    const updateHeight = () => {
      const h = viewport.height
      if (viewport.scale === 1 && Number.isFinite(h) && h >= 120) {
        shell.style.setProperty('--dashboard-height', `${Math.round(h)}px`)
      } else shell.style.removeProperty('--dashboard-height')
    }
    updateHeight()
    viewport.addEventListener('resize', updateHeight)
    return () => viewport.removeEventListener('resize', updateHeight)
  }, [])

  // --- URL <-> view state -------------------------------------------------
  // User navigation pushes a history entry *before* the state update, so the
  // canonicalising effect below sees a matching URL and does nothing. Anything
  // else that changes the view (default thread/session picked after load, a
  // deleted thread, an unknown path) is folded in with replaceState.
  const pushPath = (path: string) => {
    if (path !== window.location.pathname) window.history.pushState(null, '', path)
  }
  const replacePath = (path: string) => {
    if (path !== window.location.pathname) window.history.replaceState(null, '', path)
  }

  useEffect(() => {
    // The list has its own history entry even when desktop has a selected thread.
    replacePath(buildPath(activeTab, chatListOpen ? null : activeThreadId, activeSession, section, activeArtifactId))
  }, [activeTab, activeThreadId, activeSession, chatListOpen, section, activeArtifactId])

  useEffect(() => {
    const onPopState = () => {
      const route = parseRoute(window.location.pathname)
      setActiveTab(route.tab)
      setSection(route.section)
      if (route.tab === 'chat') {
        setChatListOpen(!route.threadId)
        if (route.threadId) setActiveThreadId(route.threadId)
      }
      if (route.tab === 'artifacts') {
        setActiveArtifactId(route.artifactId)
      }
      if (route.session) {
        setRouteSession(route.session)
        if (sessionsRef.current.some((s) => s.name === route.session)) setActiveSession(route.session)
      }
    }
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  }, [])

  const navigateTab = (tab: NavTab) => {
    // Terminal gets a bare /terminal: TerminalView may restore the remembered
    // session on first open, and the URL is then filled in with replaceState.
    const showChatList = tab === 'chat' && window.matchMedia('(width < 64rem)').matches
    if (tab === 'chat') setChatListOpen(showChatList)
    pushPath(
      tab === 'terminal'
        ? '/terminal'
        : buildPath(tab, showChatList ? null : activeThreadId, activeSession, null, activeArtifactId),
    )
    setSection(normalizeSection(tab, null))
    setActiveTab(tab)
  }

  // A path to show in Files (file:// links in chat). `n` makes each request distinct.
  const [filesOpen, setFilesOpen] = useState<{ path: string; n: number } | null>(null)
  const navigateTabRef = useRef<(tab: NavTab) => void>(() => {})
  useEffect(() => {
    const onOpen = (e: Event) => {
      const path = (e as CustomEvent<string>).detail
      if (!path) return
      setFilesOpen((cur) => ({ path, n: (cur?.n ?? 0) + 1 }))
      navigateTabRef.current('files')
    }
    window.addEventListener(OPEN_PATH_EVENT, onOpen)
    return () => window.removeEventListener(OPEN_PATH_EVENT, onOpen)
  }, [])

  useEffect(() => {
    const onOpenArtifact = (e: Event) => {
      const artifactId = (e as CustomEvent<string>).detail
      if (!artifactId) return
      setActiveArtifactId(artifactId)
      pushPath(buildPath('artifacts', null, null, null, artifactId))
      setSection(null)
      setActiveTab('artifacts')
    }
    window.addEventListener(OPEN_ARTIFACT_EVENT, onOpenArtifact)
    return () => window.removeEventListener(OPEN_ARTIFACT_EVENT, onOpenArtifact)
  }, [])

  const navigateSection = (tab: NavTab, next: string) => {
    pushPath(buildPath(tab, null, null, next))
    setSection(normalizeSection(tab, next))
    setActiveTab(tab)
  }

  navigateTabRef.current = navigateTab

  const openChatThread = (threadId: string) => {
    pushPath(buildPath('chat', threadId, null))
    setChatListOpen(false)
    setActiveThreadId(threadId)
    setActiveTab('chat')
  }

  const openChatList = () => {
    pushPath('/chat')
    setChatListOpen(true)
  }

  const openTerminalSession = (name: string) => {
    pushPath(buildPath('terminal', null, name))
    setRouteSession(name)
    setActiveSession(name)
    setActiveTab('terminal')
  }

  // Selecting a thread inside Unified Chat. Clearing it (e.g. the open thread
  // was deleted) is an automatic adjustment, so it replaces the entry.
  const selectThread = (id: string | null, keepListOpen = false) => {
    if (activeTab === 'chat') {
      const showList = !id || keepListOpen
      const path = buildPath('chat', showList ? null : id, null)
      if (!showList) pushPath(path)
      else replacePath(path)
      setChatListOpen(showList)
    }
    setActiveThreadId(id)
  }

  // Selecting a tmux session inside Terminal. Switching between sessions adds a
  // Back entry; filling in a session for a bare /terminal (TerminalView restoring
  // the remembered session) just canonicalises the URL.
  const selectSession = (name: string) => {
    if (activeTab === 'terminal') {
      const path = buildPath('terminal', null, name)
      if (parseRoute(window.location.pathname).session) pushPath(path)
      else replacePath(path)
    }
    setActiveSession(name)
  }

  // TerminalView reports the session it settled on; keep the URL in step.
  const handleTerminalSessionChange = useCallback((name: string | null) => {
    if (parseRoute(window.location.pathname).tab !== 'terminal') return
    const path = buildPath('terminal', null, name)
    if (path !== window.location.pathname) window.history.replaceState(null, '', path)
  }, [])

  // UI Comment Mode & Review Sets state
  const [commentMode, setCommentMode] = useState(false)
  // Pins are off by default; leaving comment mode (button, header or Esc) hides them again.
  const [showPins, setShowPins] = useState(false)
  useEffect(() => {
    if (!commentMode) setShowPins(false)
  }, [commentMode])
  const [commentsDrawerOpen, setCommentsDrawerOpen] = useState(false)
  const [commentSets, setCommentSets] = useState<CommentSetSummary[]>([])
  const [activeCommentSet, setActiveCommentSet] = useState<CommentSetDetail | null>(null)
  const [focusedCommentId, setFocusedCommentId] = useState<string | null>(null)

  const refreshDocker = useCallback(async () => {
    try {
      const data = await api.dockerContainers()
      setDocker(data)
    } catch {
      // keep previous state
    }
  }, [])

  const refreshHarnesses = useCallback(async () => {
    setHarnessesLoading(true)
    try {
      const res = await api.harnesses()
      setHarnesses(res.harnesses)
    } finally {
      setHarnessesLoading(false)
    }
  }, [])

  const refreshSessions = useCallback(async () => {
    try {
      const res = await api.terminalSessions()
      setSessions(res.sessions)
      sessionsRef.current = res.sessions
      setActiveSession((prev) => {
        if (prev && res.sessions.some((s) => s.name === prev)) return prev
        return res.sessions[0]?.name ?? null
      })
    } catch {
      // ignore
    }
  }, [])

  const refreshThreads = useCallback(async () => {
    try {
      const res = await api.chatThreads()
      setThreads(res.threads)
      setActiveThreadId((prev) => {
        if (prev && res.threads.some((t) => t.id === prev)) return prev
        return res.threads.find((t) => !t.archived)?.id ?? res.threads[0]?.id ?? null
      })
    } catch {
      // ignore
    }
  }, [])

  const refreshComments = useCallback(async () => {
    try {
      const [listRes, activeRes] = await Promise.all([api.commentSets(), api.activeCommentSet()])
      setCommentSets(listRes.sets)
      setActiveCommentSet(activeRes)
    } catch {
      // ignore
    }
  }, [])

  useEffect(() => {
    api.systemSnapshot().then(setSnapshot).catch(() => {})
    api.tailscaleStatus().then(setTailscale).catch(() => {})
    refreshDocker()
    refreshHarnesses()
    refreshSessions()
    refreshThreads()
    refreshComments()

    const poll = setInterval(() => {
      refreshDocker()
      refreshSessions()
      refreshComments()
      api.tailscaleStatus().then(setTailscale).catch(() => {})
    }, 15000)
    return () => clearInterval(poll)
  }, [refreshDocker, refreshHarnesses, refreshSessions, refreshThreads, refreshComments])

  useEffect(() => {
    let ws: WebSocket | null = null
    let timer: number | null = null
    let cancelled = false

    const connect = () => {
      if (cancelled) return
      ws = new WebSocket(wsUrl('/ws/system'))
      ws.onopen = () => setWsConnected(true)
      ws.onmessage = (evt) => {
        try {
          const data = JSON.parse(String(evt.data)) as SystemSnapshot
          setSnapshot(data)
          setCpuHistory((prev) => [...prev.slice(-29), data.cpu.percent])
          setMemHistory((prev) => [...prev.slice(-29), data.memory.percent])
        } catch {
          // ignore malformed frame
        }
      }
      ws.onclose = () => {
        setWsConnected(false)
        if (!cancelled) {
          timer = window.setTimeout(connect, 2500)
        }
      }
    }

    connect()
    return () => {
      cancelled = true
      if (timer !== null) clearTimeout(timer)
      ws?.close()
    }
  }, [])

  const openHarnessTerminal = async (harnessId: string, mode: 'cli' | 'login') => {
    setBannerError(null)
    try {
      const res = await api.launchHarnessTerminal(harnessId, mode)
      await refreshSessions()
      openTerminalSession(res.session.name)
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err))
    }
  }

  const startHarnessChat = async (harnessId: string) => {
    setBannerError(null)
    try {
      const res = await api.createChatThread({
        harness_id: harnessId, // workspace: the backend's default (AOD_DEFAULT_CWD)
      })
      await refreshThreads()
      openChatThread(res.thread.id)
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err))
    }
  }

  /** Files tab: a new agent chat whose workspace is the chosen folder. */
  const startAgentInFolder = async (harnessId: string, dir: string) => {
    const res = await api.createChatThread({ harness_id: harnessId, workspace_path: dir })
    await refreshThreads()
    openChatThread(res.thread.id)
  }

  const attachSession = (name: string) => {
    refreshSessions()
    openTerminalSession(name)
  }

  const handleCreateComment = async (target: DomTargetInfo, body: string) => {
    const setName = activeCommentSet?.name ?? 'default'
    const res = await api.addUiComment(setName, {
      tab: activeTab,
      selector: target.selector,
      element_tag: target.tag,
      element_label: target.label,
      element_text: target.text,
      rect: target.rect,
      body,
      author: 'You',
    })
    await refreshComments()
    setFocusedCommentId(res.comment.id)
    setCommentsDrawerOpen(true)
  }

  const handleFocusComment = (comment: UiComment) => {
    if (comment.tab !== activeTab) {
      navigateTab(comment.tab)
    }
    setFocusedCommentId(null)
    window.setTimeout(() => setFocusedCommentId(comment.id), 30)
    setCommentsDrawerOpen(true)
  }

  const handleSwitchCommentSet = async (name: string) => {
    await api.activateCommentSet(name)
    setFocusedCommentId(null)
    await refreshComments()
  }

  const handleCreateCommentSet = async (name: string, description: string) => {
    await api.createCommentSet(name, description, true)
    setFocusedCommentId(null)
    await refreshComments()
  }

  const handleDeleteCommentSet = async (name: string) => {
    await api.deleteCommentSet(name)
    setFocusedCommentId(null)
    await refreshComments()
  }

  const handleToggleCommentStatus = async (comment: UiComment) => {
    const setName = activeCommentSet?.name ?? 'default'
    await api.updateUiComment(setName, comment.id, {
      status: comment.status === 'resolved' ? 'open' : 'resolved',
    })
    await refreshComments()
  }

  const handleDeleteComment = async (commentId: string) => {
    const setName = activeCommentSet?.name ?? 'default'
    await api.deleteUiComment(setName, commentId)
    await refreshComments()
  }

  const handleReplyComment = async (commentId: string, body: string) => {
    const setName = activeCommentSet?.name ?? 'default'
    await api.addCommentReply(setName, commentId, {
      body,
      author: 'You',
      author_type: 'user',
    })
    await refreshComments()
  }

  const runningContainers = docker?.containers.filter((c) => c.status === 'running').length ?? 0
  const openCommentCount = (activeCommentSet?.comments ?? []).filter((c) => c.status === 'open').length
  const activeTabLabel = NAV_ITEMS.find((item) => item.id === activeTab)?.label
  const isWorkspace = activeTab === 'chat' || activeTab === 'terminal'

  return (
    <div ref={viewportRef} className="flex h-[var(--dashboard-height,100dvh)] w-full overflow-hidden bg-slate-950 text-slate-100">
      <Sidebar
        activeTab={activeTab}
        onSelect={navigateTab}
        activeSection={section}
        onSelectSection={navigateSection}
        sectionCounts={{ containers: docker?.containers.length }}
        desktopHidden={desktopSidebarHidden}
        onHideDesktop={() => setDesktopSidebarHidden(true)}
        onPinDesktop={() => setDesktopSidebarHidden(false)}
        desktopOverlayOpen={desktopOverlayOpen}
        onCloseDesktopOverlay={closeDesktopOverlay}
        mobileOpen={mobileOpen}
        onCloseMobile={closeMobileNavigation}
        wsConnected={wsConnected}
        tailscale={tailscale}
        sessionCount={sessions.length}
        runningContainers={runningContainers}
        threadCount={threads.length}
        commentMode={commentMode}
        onToggleCommentMode={() => setCommentMode((v) => !v)}
        showPins={showPins}
        onTogglePins={() => setShowPins((v) => !v)}
        commentsDrawerOpen={commentsDrawerOpen}
        onToggleCommentsDrawer={() => setCommentsDrawerOpen((v) => !v)}
        activeCommentSetName={activeCommentSet?.name ?? 'default'}
        openCommentCount={openCommentCount}
        themeMode={themeMode}
        onChangeThemeMode={setThemeMode}
        accentColor={accentColor}
        textSize={textSize}
        onChangeTextSize={setTextSize}
        onChangeAccentColor={setAccentColor}
      />

      <div className="flex-1 flex flex-col min-w-0 overflow-hidden">
        {/* Desktop compact top bar when sidebar is hidden */}
        {desktopSidebarHidden && (
          <DesktopCollapsedBar
            activeTab={activeTab}
            recentTabs={recentTabs}
            activeSection={section}
            sectionCounts={{ containers: docker?.containers.length }}
            sessionCount={sessions.length}
            runningContainers={runningContainers}
            threadCount={threads.length}
            onSelect={navigateTab}
            onSelectSection={navigateSection}
            onCloseTab={(tab) => {
              const remaining = recentTabs.filter((t) => t !== tab)
              if (remaining.length === 0) return
              if (activeTab === tab) {
                const idx = recentTabs.indexOf(tab)
                navigateTab(recentTabs[idx - 1] ?? remaining[0])
              }
              setRecentTabs(remaining)
              setMountedTabs((prev) => prev.filter((t) => t !== tab))
            }}
            onOpenOverlay={() => setDesktopOverlayOpen(true)}
            commentMode={commentMode}
            onToggleCommentMode={() => setCommentMode((v) => !v)}
            commentsDrawerOpen={commentsDrawerOpen}
            onToggleCommentsDrawer={() => setCommentsDrawerOpen((v) => !v)}
            activeCommentSetName={activeCommentSet?.name ?? 'default'}
            openCommentCount={openCommentCount}
          />
        )}

        {/* Mobile top header */}
        <header data-comment-ui="true" className="flex shrink-0 md:hidden items-center gap-2 px-2 py-1 border-b border-slate-800/80 bg-slate-950">
          <button
            onClick={() => setMobileOpen(true)}
            className="grid size-11 shrink-0 place-items-center rounded-md text-slate-300 hover:bg-slate-800"
            aria-label="Open navigation"
            aria-haspopup="dialog"
            aria-expanded={mobileOpen}
          >
            <Menu className="h-5 w-5" />
          </button>
          <span className="min-w-0 flex-1 truncate text-sm font-semibold text-slate-100">{activeTabLabel}</span>
          <div className="flex shrink-0 items-center gap-1">
            <button
              onClick={() => setCommentMode((v) => !v)}
              className={`grid size-11 place-items-center rounded-md ${
                commentMode ? 'bg-cyan-400 text-slate-950' : 'text-slate-300 hover:bg-slate-800'
              }`}
              aria-label="Comment mode"
              aria-pressed={commentMode}
            >
              <MessageSquarePlus className="h-5 w-5" />
            </button>
            <button
              onClick={() => setCommentsDrawerOpen((v) => !v)}
              className="relative grid size-11 place-items-center rounded-md text-slate-300 hover:bg-slate-800"
              aria-label={`UI comments (${openCommentCount} open)`}
              aria-expanded={commentsDrawerOpen}
            >
              <MessageSquare className="h-5 w-5" />
              {openCommentCount > 0 && (
                <span className="absolute right-0.5 top-0.5 rounded-full bg-cyan-400 px-1 text-[10px] font-semibold tabular-nums text-slate-950">
                  {openCommentCount}
                </span>
              )}
            </button>
            <span
              role="img"
              aria-label={wsConnected ? 'Live stream connected' : 'Live stream reconnecting'}
              className={`mx-1 h-2 w-2 rounded-full ${wsConnected ? 'bg-emerald-400' : 'bg-amber-400'}`}
            />
          </div>
        </header>

        <main className={`min-h-0 flex-1 overflow-y-auto ${
          isWorkspace ? `${activeTab === 'chat' ? 'sm:p-2' : 'p-2'} md:p-3` : 'p-3 sm:p-4 md:p-6'
        }`}>
          <div className={isWorkspace || activeTab === 'files' || activeTab === 'artifacts' ? 'flex h-full flex-col' : 'mx-auto max-w-7xl'}>
            {bannerError && (
              <div className="mb-4 flex shrink-0 items-center justify-between rounded-lg bg-rose-500/10 border border-rose-500/30 px-4 py-2.5 text-xs text-rose-200">
                <span className="min-w-0 wrap-anywhere">{bannerError}</span>
                <button onClick={() => setBannerError(null)} className="text-rose-300 hover:text-rose-100 ml-4">
                  Dismiss
                </button>
              </div>
            )}
            {mountedTabs.includes('overview') && (
              <div className={activeTab === 'overview' ? 'block' : 'hidden'}>
                <OverviewView
                  snapshot={snapshot}
                  cpuHistory={cpuHistory}
                  memHistory={memHistory}
                  harnesses={harnesses}
                  docker={docker}
                  sessions={sessions}
                  onNavigate={navigateTab}
                  onStartHarnessChat={startHarnessChat}
                  onOpenHarnessTerminal={openHarnessTerminal}
                  onAttachSession={attachSession}
                />
              </div>
            )}
            {mountedTabs.includes('chat') && (
              <div className={activeTab === 'chat' ? 'flex h-full flex-col' : 'hidden'}>
                <ChatView
                  harnesses={harnesses}
                  threads={threads}
                  activeThreadId={activeThreadId}
                  showThreadList={chatListOpen}
                  onShowThreadList={openChatList}
                  onSelectThread={selectThread}
                  onRefreshThreads={refreshThreads}
                  onAttachTerminalSession={attachSession}
                />
              </div>
            )}
            {mountedTabs.includes('artifacts') && (
              <div className={activeTab === 'artifacts' ? 'flex h-full flex-col' : 'hidden'}>
                <ArtifactsView
                  activeArtifactId={activeArtifactId}
                  onSelectArtifact={(id) => {
                    setActiveArtifactId(id)
                    if (activeTab === 'artifacts') {
                      pushPath(buildPath('artifacts', null, null, null, id))
                    }
                  }}
                  onOpenChatThread={openChatThread}
                />
              </div>
            )}
            {mountedTabs.includes('voice') && (
              <div className={activeTab === 'voice' ? 'block' : 'hidden'}>
                {/* `active` so a hidden Voice tab stops the microphone and any playback. */}
                <VoiceView threads={threads} active={activeTab === 'voice'} />
              </div>
            )}
            {mountedTabs.includes('brain') && (
              <div className={activeTab === 'brain' ? 'block' : 'hidden'}>
                <BrainView
                  section={normalizeSection('brain', section) as BrainSection}
                  onOpenChatThread={openChatThread}
                  onRefreshThreads={refreshThreads}
                />
              </div>
            )}
            {mountedTabs.includes('terminal') && (
              <div className={activeTab === 'terminal' ? 'flex h-full flex-col' : 'hidden'}>
                <TerminalView
                  harnesses={harnesses}
                  sessions={sessions}
                  activeSession={activeSession}
                  onSelectSession={selectSession}
                  initialSession={routeSession}
                  onSessionChange={handleTerminalSessionChange}
                  onRefreshSessions={refreshSessions}
                  onOpenThread={(tid) => {
                    void refreshThreads()
                    openChatThread(tid)
                  }}
                  accentColor={accentColor}
                />
              </div>
            )}
            {mountedTabs.includes('harnesses') && (
              <div className={activeTab === 'harnesses' ? 'block' : 'hidden'}>
                <HarnessesView
                  section={normalizeSection('harnesses', section) as CredentialsSection}
                  harnesses={harnesses}
                  loading={harnessesLoading}
                  onRefresh={refreshHarnesses}
                  onStartHarnessChat={startHarnessChat}
                  onOpenHarnessTerminal={openHarnessTerminal}
                />
              </div>
            )}
            {mountedTabs.includes('files') && (
              <div className={activeTab === 'files' ? 'flex h-full flex-col' : 'hidden'}>
                <FilesView onOpenTerminal={attachSession} onStartAgent={startAgentInFolder} openRequest={filesOpen} />
              </div>
            )}
            {mountedTabs.includes('desktop') && (
              <div className={activeTab === 'desktop' ? 'block' : 'hidden'}>
                <DesktopView dnsName={tailscale?.dns_name} />
              </div>
            )}
            {mountedTabs.includes('docker') && (
              <div className={activeTab === 'docker' ? 'block' : 'hidden'}>
                <DockerView docker={docker} onRefresh={refreshDocker} section={normalizeSection('docker', section) as DockerSection} />
              </div>
            )}
            {mountedTabs.includes('system') && (
              <div className={activeTab === 'system' ? 'block' : 'hidden'}>
                {normalizeSection('system', section) === 'sessions' ? (
                  <SessionCleanupView onOpenThread={openChatThread} />
                ) : (
                  <SystemView snapshot={snapshot} tailscale={tailscale} />
                )}
              </div>
            )}
          </div>
        </main>
      </div>

      <CommentModeLayer
        enabled={commentMode}
        onToggleMode={() => setCommentMode((v) => !v)}
        onEscapeExit={() => {
          setCommentMode(false)
          setCommentsDrawerOpen(false)
        }}
        showPins={showPins}
        activeTab={activeTab}
        activeSetName={activeCommentSet?.name ?? 'default'}
        comments={activeCommentSet?.comments ?? []}
        focusedCommentId={focusedCommentId}
        onCreateComment={handleCreateComment}
        onClickPin={handleFocusComment}
      />

      <CommentsDrawer
        open={commentsDrawerOpen}
        onClose={() => setCommentsDrawerOpen(false)}
        activeTab={activeTab}
        sets={commentSets}
        activeSet={activeCommentSet}
        focusedCommentId={focusedCommentId}
        onSwitchSet={handleSwitchCommentSet}
        onCreateSet={handleCreateCommentSet}
        onDeleteSet={handleDeleteCommentSet}
        onRefresh={refreshComments}
        onFocusComment={handleFocusComment}
        onToggleStatus={handleToggleCommentStatus}
        onDeleteComment={handleDeleteComment}
        onReply={handleReplyComment}
      />
    </div>
  )
}
