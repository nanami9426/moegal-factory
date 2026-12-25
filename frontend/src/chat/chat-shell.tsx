import { useEffect, useId, useRef, useState, type ReactNode, type RefObject } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { ChevronRight, Cloud, Monitor, PanelLeft, PanelLeftClose, SquarePen, X } from "lucide-react"
import type { SessionSummary } from "./session"
import type { useSessions } from "./use-sessions"
import { AccountMenu } from "@/auth/account-menu"
import { executionNames, type ExecutionEnvironment } from "@/auth/session"
import { SettingsPage } from "@/auth/SettingsPage"
import { CreateProjectDialog, LocationFilterMenu } from "@/workspaces/projects"
import type { ProjectFilter, useProjects } from "@/workspaces/use-projects"
import { ProjectActions } from "@/workspaces/project-actions"
import { FilePanel, FilePanelContext, type FileTarget } from "@/workspaces/file-panel"
import "@/workspaces/workspaces.css"
import { HistoryRow } from "./history-row"
import { Monogram } from "@/components/monogram"

type History = ReturnType<typeof useSessions>
const desktopQuery = "(min-width: 768px)"

interface ShellProps {
  history: History
  activeId: string | null
  onHome: () => void
  onNew: (workspaceId: string | null) => void
  onCreated: (id: string) => void
  onDelete: (id: string) => Promise<void>
  onSettings: () => void
  onReturnToChat?: () => void
  workspaceId: string | null
  projects: ReturnType<typeof useProjects>
  defaultEnvironment?: ExecutionEnvironment
  composerRef: RefObject<HTMLTextAreaElement | null>
  fileRevision: string
  executionNotice?: ReactNode
  taskPanel: ReactNode
  traceButton: ReactNode
  children: ReactNode
}

function HomeLink({ onHome }: { onHome: () => void }) {
  return (
    <a href="/" className="home-link brand" aria-label="Moegal 主页" title="返回主页"
      onClick={event => {
        if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return
        event.preventDefault()
        onHome()
      }}>
      <Monogram size="brand" /><span>Moegal</span>
    </a>
  )
}

interface SidebarProps extends Omit<ShellProps,
  "children" | "workspaceId" | "fileRevision" | "executionNotice" | "taskPanel" | "traceButton" | "onReturnToChat"
> {
  chatFilter: ProjectFilter
  setChatFilter: (filter: ProjectFilter) => void
  onCloseDrawer?: () => void
  expanded: Set<string>
  onToggleProject: (id: string) => void
}

function Sidebar({ history, activeId, onHome, onNew, onCloseDrawer, onDelete, onSettings, projects, expanded,
  onToggleProject, onCreated, composerRef, defaultEnvironment, chatFilter, setChatFilter }: SidebarProps) {
  const navId = useId()
  const groups = new Map<string | null, SessionSummary[]>()
  for (const session of history.sessions) {
    const key = session.workspace_id ?? null
    if (!key && chatFilter !== "all") {
      // 新对话在服务端确认前暂用当前偏好。早期会话没有环境字段，默认归入云端。
      const location = history.savedIds.has(session.session_id)
        ? session.last_execution_environment ?? "sandbox" : defaultEnvironment
      if (location !== chatFilter) continue
    }
    const group = groups.get(key)
    if (group) group.push(session)
    else groups.set(key, [session])
  }
  function historyRows(rows: SessionSummary[] | undefined) {
    return rows?.map(session => <HistoryRow key={session.session_id} session={session}
      onRename={history.savedIds.has(session.session_id) ? history.rename : undefined}
      active={session.session_id === activeId} onSelect={onCloseDrawer} onDelete={onDelete} />)
  }
  return (
    <nav className="sidebar-content" aria-label="聊天导航">
      <div className="sidebar-top">
        <HomeLink onHome={onHome} />
        {onCloseDrawer && <button type="button" className="rail-icon" onClick={onCloseDrawer}
          aria-label="关闭历史侧栏" title="关闭历史侧栏"><X /></button>}
      </div>
      <button type="button" className="sidebar-new new-chat" aria-label="新对话" title="新对话" onClick={() => onNew(null)}>
        <SquarePen />新对话
      </button>
      <div className="history-scroll">
        {history.error && <div className="history-status" role="status">历史加载失败
          <button type="button" onClick={history.refresh}>重试</button>
        </div>}
        <section aria-labelledby={navId + "-projects"}>
          <div className="project-heading">
            <h2 className="history-heading" id={navId + "-projects"}>项目</h2>
            <LocationFilterMenu target="项目" filter={projects.filter} setFilter={projects.setFilter} />
            <CreateProjectDialog create={projects.create} onCreated={onCreated} composerRef={composerRef}
              defaultEnvironment={projects.filter === "all" ? defaultEnvironment : projects.filter} />
          </div>
          {projects.error && <div className="history-status" role="status">项目加载失败
            <button type="button" onClick={projects.load}>重试</button>
          </div>}
          {projects.filter !== "all" && projects.loaded && !projects.error && !projects.visible.length &&
            <p className="history-status">暂无{projects.filter === "windows" ? "本机" : "云端"}项目</p>}
          {projects.visible.map(project => {
            const open = expanded.has(project.id)
            const listId = navId + project.id
            const rows = groups.get(project.id)
            const location = executionNames[project.execution_environment]
            return <div key={project.id} className="project-branch">
              <div className="project-row">
                <button type="button" className="project-disclosure" aria-expanded={open} aria-controls={listId}
                  title={project.name + " · " + location} aria-description={location} onClick={() => onToggleProject(project.id)}>
                  <ChevronRight className="disclosure-arrow" aria-hidden="true" />
                  {project.execution_environment === "windows" ? <Monitor aria-hidden="true" /> : <Cloud aria-hidden="true" />}
                  <span>{project.name}</span>
                </button>
                <ProjectActions name={project.name} onNew={() => onNew(project.id)} onRemove={() => projects.remove(project.id)} />
              </div>
              <div id={listId} className="project-chats" hidden={!open}>
                {open && (rows?.length ? historyRows(rows) : !history.error && <p className="history-status">
                  {history.loading ? "正在读取…" : "暂无聊天"}</p>)}
              </div>
            </div>
          })}
        </section>
        <section aria-labelledby={navId + "-recent"}>
          <div className="project-heading">
            <h2 className="history-heading" id={navId + "-recent"}>最近</h2>
            <LocationFilterMenu target="普通聊天" filter={chatFilter} setFilter={setChatFilter} />
          </div>
          {!groups.has(null) && !history.error && <p className="history-status">
            {history.loading ? "正在读取历史…" : chatFilter === "all" ? "还没有普通聊天" :
              chatFilter === "windows" ? "暂无本机聊天" : "暂无云端聊天"}
          </p>}
          {historyRows(groups.get(null))}
        </section>
      </div>
      {onCloseDrawer && <AccountMenu side="top" onSettings={() => { onCloseDrawer(); onSettings() }} />}
    </nav>
  )
}

export function ChatShell({
  history, activeId, onHome, onNew, onDelete, onSettings, onReturnToChat, children,
  workspaceId, projects, defaultEnvironment, composerRef, onCreated, fileRevision, executionNotice, taskPanel, traceButton,
}: ShellProps) {
  const settings = !!onReturnToChat
  const project = projects.items.find(p => p.id === workspaceId)
  const [collapsed, setCollapsed] = useState(false)
  const sidebarId = useId()
  const toggleLabel = collapsed ? "展开历史侧栏" : "折叠历史侧栏"
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [isDesktop, setIsDesktop] = useState(() => window.matchMedia(desktopQuery).matches)
  const [expanded, setExpanded] = useState(new Set<string>())
  const [chatFilter, setChatFilter] = useState<ProjectFilter>("all")
  const focusComposer = useRef(false)
  const [deletedId, setDeletedId] = useState<string | null>(null)
  const title = history.sessions.find(session => session.session_id === activeId)?.title
  const [fileHandle] = useState(() => Dialog.createHandle<FileTarget>())
  const [fileRefresh, setFileRefresh] = useState(0)
  const files = {
    base: workspaceId ? "/workspaces/" + workspaceId : "/sessions/" + activeId,
    environment: workspaceId ? project?.execution_environment : defaultEnvironment,
    revision: fileRevision + "/" + fileRefresh,
    handle: fileHandle,
  }

  useEffect(() => {
    if (workspaceId) setExpanded(previous => previous.has(workspaceId) ? previous : new Set(previous).add(workspaceId))
  }, [workspaceId])

  function toggleProject(id: string) {
    setExpanded(previous => {
      const next = new Set(previous)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  useEffect(() => {
    if (!settings && !activeId && focusComposer.current && !drawerOpen) composerRef.current?.focus()
  }, [settings, activeId, workspaceId, drawerOpen, composerRef])

  function startChat(id: string | null) {
    if (id) setExpanded(previous => new Set(previous).add(id))
    focusComposer.current = true
    setDrawerOpen(false)
    onNew(id)
  }

  function projectCreated(id: string) {
    focusComposer.current = true
    setDrawerOpen(false)
    onCreated(id)
  }

  async function deleteSession(id: string) {
    await onDelete(id)
    setDeletedId(id)
    if (id === activeId) setDrawerOpen(false)
  }

  useEffect(() => {
    if (!deletedId) return
    const timer = window.setTimeout(() => setDeletedId(null), 3000)
    return () => window.clearTimeout(timer)
  }, [deletedId])

  useEffect(() => {
    const desktop = window.matchMedia(desktopQuery)
    const onResize = () => {
      setIsDesktop(desktop.matches)
      if (desktop.matches) setDrawerOpen(false)
    }
    desktop.addEventListener("change", onResize)
    onResize()
    return () => desktop.removeEventListener("change", onResize)
  }, [])

  // 设置独占整个窗口，但保留聊天侧栏的折叠状态和已展开项目。
  if (onReturnToChat) return <SettingsPage onReturnToChat={onReturnToChat}>{children}</SettingsPage>

  const sidebarProps = { history, activeId, expanded, projects, defaultEnvironment, chatFilter, setChatFilter,
    composerRef, onSettings, onToggleProject: toggleProject,
    onCreated: projectCreated, onNew: startChat, onDelete: deleteSession }
  return (
    <Dialog.Root open={drawerOpen} onOpenChange={open => {
      setDrawerOpen(open)
      if (open) { focusComposer.current = false; void history.refresh() }
    }}>
      <div className="chat-shell">
        <div className="sidebar-rail">
          <button type="button" className="rail-icon" aria-controls={sidebarId} aria-expanded={!collapsed}
            aria-label={toggleLabel} title={toggleLabel} onClick={() => setCollapsed(value => !value)}>
            {collapsed ? <PanelLeft /> : <PanelLeftClose />}
          </button>
          {isDesktop && <AccountMenu side="right" onSettings={onSettings} />}
        </div>
        <aside className="desktop-sidebar" id={sidebarId} hidden={collapsed}>
          <Sidebar {...sidebarProps} onHome={onHome} />
        </aside>
        <div className="chat-page">
          <header className="masthead">
            <Dialog.Trigger aria-label="打开历史侧栏" className="rail-icon mobile-only"><PanelLeft /></Dialog.Trigger>
            <span className="thread-title" title={title}>{title ?? (activeId ? "聊天对话" : "新对话")}</span>
            <div className="chat-toolbar">
              {executionNotice}
              {traceButton}
              {(workspaceId || activeId) && <FilePanel key={files.base} {...files} project={!!workspaceId}
                name={workspaceId ? project?.name ?? "当前项目" : title || "本对话"}
                onClose={() => setFileRefresh(previous => previous + 1)} />}
              {taskPanel}
            </div>
          </header>
          <div className="chat-workarea">
            <FilePanelContext value={activeId ? files : null}>{children}</FilePanelContext>
          </div>
        </div>
      </div>
      <div className="toast-notice" role="status" aria-live="polite" aria-atomic="true">
        {deletedId && <span key={deletedId}>已删除</span>}
      </div>
      <Dialog.Portal>
        <Dialog.Backdrop className="history-backdrop" />
        <Dialog.Popup className="history-drawer" aria-describedby={undefined}
          finalFocus={() => focusComposer.current ? composerRef.current : true}>
          <Dialog.Title className="sr-only">聊天历史</Dialog.Title>
          <Sidebar {...sidebarProps} onCloseDrawer={() => setDrawerOpen(false)}
            onHome={() => { focusComposer.current = true; setDrawerOpen(false); onHome() }} />
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
