import { useEffect, useId, useRef, useState, type ReactNode, type RefObject } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { ChevronRight, Cloud, Monitor, PanelLeft, PanelLeftClose, SquarePen, X } from "lucide-react"
import { useLocation, useNavigate } from "react-router"
import type { SessionSummary } from "./session"
import type { useSessions } from "./use-sessions"
import { AccountMenu } from "@/auth/account-menu"
import { fixedLocation, sourceNames, type Source } from "@/api/client"
import { useLibraries, type Library } from "./libraries"
import { executionNames, useConnections, type ExecutionEnvironment } from "@/auth/session"
import { SettingsPage } from "@/auth/SettingsPage"
import { CreateProjectDialog, LocationFilterMenu } from "@/workspaces/projects"
import type { ProjectFilter, useProjects } from "@/workspaces/use-projects"
import { ProjectActions } from "@/workspaces/project-actions"
import { FilePanel, FilePanelContext, type FileTarget } from "@/workspaces/file-panel"
import "@/workspaces/workspaces.css"
import { HistoryRow } from "./history-row"
import { chatPath } from "./chat-path"
import { Monogram } from "@/components/monogram"
import { directoryActions } from "@/desktop/native-files"

type History = ReturnType<typeof useSessions>
const desktopQuery = "(min-width: 768px)"

interface ShellProps {
  history: History
  activeId: string | null
  onHome: () => void
  onNew: (workspaceId: string | null, target?: Source) => void
  onCreated: (id: string, target: Source) => void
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
  onDelete: (id: string, owner: Library) => Promise<void>
  chatFilter: ProjectFilter
  setChatFilter: (filter: ProjectFilter) => void
  onCloseDrawer?: () => void
  onProjectFiles: (id: string, scope: string) => void
}

interface HistoryItem {
  session: SessionSummary
  owner: Library
}

function Sidebar({ history, activeId, onHome, onNew, onCloseDrawer, onDelete, onSettings, projects,
  onProjectFiles, onCreated, composerRef, defaultEnvironment, chatFilter, setChatFilter }: SidebarProps) {
  const navId = useId()
  const { defaultSource, cloudState, requestLogin } = useConnections()
  const { libraries, current } = useLibraries()
  const groups = new Map<string | null, HistoryItem[]>()
  for (const owner of libraries) {
    const list = owner.chat.history
    for (const session of list.sessions) {
      const key = session.workspace_id ? owner.account.scope + ":" + session.workspace_id : null
      if (!key && chatFilter !== "all") {
        const location = fixedLocation[owner.account.source] ?? (list.savedIds.has(session.session_id)
          ? session.last_execution_environment ?? "sandbox" : defaultEnvironment)
        if (location !== chatFilter) continue
      }
      const group = groups.get(key)
      if (group) group.push({ session, owner })
      else groups.set(key, [{ session, owner }])
    }
  }
  groups.get(null)?.sort((a, b) => Date.parse(b.session.updated_at) - Date.parse(a.session.updated_at))
  const visible = libraries.flatMap(owner => owner.projects.items
    .filter(p => projects.filter === "all" || p.execution_environment === projects.filter)
    .map(project => ({ project, owner })))
  function historyRows(rows?: HistoryItem[]) {
    return rows?.map(({ session, owner }) => {
      const list = owner.chat.history
      return <HistoryRow key={owner.account.scope + ":" + session.session_id} session={session} scope={owner.account.scope} source={owner.account.source}
        onRename={list.savedIds.has(session.session_id) ? list.rename : undefined}
        active={owner === current && session.session_id === activeId} onSelect={onCloseDrawer}
        onDelete={id => onDelete(id, owner)} />
    })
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
        {defaultSource !== "legacy" && <span className="new-location">{sourceNames[defaultSource]}</span>}
      </button>
      <div className="history-scroll">
        {libraries.map(({ account, chat }) => chat.history.error &&
          <div key={account.scope} className="history-status" role="status">
            {account.source !== "legacy" && sourceNames[account.source]}历史加载失败
            <button type="button" onClick={chat.history.refresh}>重试</button>
          </div>)}
        <section aria-labelledby={navId + "-projects"}>
          <div className="project-heading">
            <h2 className="history-heading" id={navId + "-projects"}>项目</h2>
            <LocationFilterMenu target="项目" filter={projects.filter} setFilter={projects.setFilter} />
            <CreateProjectDialog onCreated={onCreated} composerRef={composerRef}
              defaultEnvironment={projects.filter === "all" ? fixedLocation[defaultSource] ?? defaultEnvironment : projects.filter} />
          </div>
          {libraries.map(({ account, projects: list }) => list.error &&
            <div key={account.scope} className="history-status" role="status">
              {account.source !== "legacy" && sourceNames[account.source]}项目加载失败
              <button type="button" onClick={list.load}>重试</button>
            </div>)}
          {projects.filter !== "all" && projects.loaded && !projects.error && !visible.length &&
            <p className="history-status">{projects.filter === "sandbox" && cloudState === "guest"
              ? <>登录后才能查看云端项目。<button onClick={() => requestLogin("project")}>登录云端</button></>
              : <>暂无{projects.filter === "windows" ? sourceNames.local : sourceNames.cloud}项目</>}</p>}
          {visible.map(({ project, owner }) => {
            const key = owner.account.scope + ":" + project.id
            const open = owner.projects.expanded.has(project.id)
            const listId = navId + key
            const rows = groups.get(key)
            const location = executionNames[project.execution_environment]
            return <div key={key} className="project-branch">
              <ProjectActions name={project.name} onNew={() => onNew(project.id, owner.account.source)}
                native={directoryActions(owner.account, "/workspaces/" + project.id, "", undefined, "复制项目路径")}
                onFiles={() => onProjectFiles(project.id, owner.account.scope)} onRemove={() => owner.projects.remove(project.id)}>
                <button type="button" className="project-disclosure" aria-expanded={open} aria-controls={listId}
                  title={project.name + " · " + location} aria-description={location}
                  onClick={() => owner.projects.setProjectOpen(project.id, !open)}>
                  <ChevronRight className="disclosure-arrow" aria-hidden="true" />
                  {project.execution_environment === "windows" ? <Monitor aria-hidden="true" /> : <Cloud aria-hidden="true" />}
                  <span>{project.name}</span>
                </button>
              </ProjectActions>
              <div id={listId} className="project-chats" hidden={!open}>
                {open && (rows?.length ? historyRows(rows) : !owner.chat.history.error && <p className="history-status">
                  {owner.chat.history.loading ? "正在读取…" : "暂无聊天"}</p>)}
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
            {chatFilter === "sandbox" && cloudState === "guest"
              ? <>登录后才能查看云端聊天。<button onClick={() => requestLogin("link")}>登录云端</button></>
              : history.loading ? "正在读取历史…" : chatFilter === "all" ? "还没有普通聊天" :
              chatFilter === "windows" ? "暂无本地聊天" : "暂无云端聊天"}
          </p>}
          {historyRows(groups.get(null))}
        </section>
      </div>
      {onCloseDrawer && <AccountMenu side="top" onSettings={() => { onCloseDrawer(); onSettings() }} />}
    </nav>
  )
}

export function ChatShell({
  history, activeId, onHome, onNew, onSettings, onReturnToChat, children,
  workspaceId, projects, defaultEnvironment, composerRef, onCreated, fileRevision, executionNotice, taskPanel, traceButton,
}: ShellProps) {
  const { current, libraries } = useLibraries()
  const settings = !!onReturnToChat
  const project = projects.items.find(p => p.id === workspaceId)
  const [collapsed, setCollapsed] = useState(false)
  const sidebarId = useId()
  const toggleLabel = collapsed ? "展开历史侧栏" : "折叠历史侧栏"
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [isDesktop, setIsDesktop] = useState(() => window.matchMedia(desktopQuery).matches)
  const [chatFilter, setChatFilter] = useState<ProjectFilter>("all")
  const focusComposer = useRef(false)
  const [deletedId, setDeletedId] = useState<string | null>(null)
  const title = activeId ? history.sessions.find(session => session.session_id === activeId)?.title : project?.name
  const [fileHandle] = useState(() => Dialog.createHandle<FileTarget>())
  const location = useLocation()
  const navigate = useNavigate()
  const [fileRefresh, setFileRefresh] = useState(0)
  const files = {
    base: workspaceId ? "/workspaces/" + workspaceId : "/sessions/" + activeId,
    environment: workspaceId ? project?.execution_environment : defaultEnvironment,
    revision: fileRevision + "/" + fileRefresh,
    handle: fileHandle,
  }

  function openProjectFiles(id: string, scope: string): void {
    setDrawerOpen(false)
    if (id === workspaceId && scope === current.account.scope) {
      fileHandle.open(null)
      return
    }
    // 直接进入项目页面，不走清空输入的新建流程。两端的项目编号可能相同。
    void navigate(chatPath(id, null), { state: { accountScope: scope, openProjectFiles: id } })
  }

  useEffect(() => {
    if (!workspaceId || location.state?.openProjectFiles !== workspaceId ||
      location.state.accountScope !== current.account.scope) return
    fileHandle.open(null)
    // 面板打开后消费一次性请求，前进、后退或刷新时不再自动弹出。
    void navigate(location.pathname, { replace: true, state: { accountScope: current.account.scope } })
  }, [workspaceId, location, current.account.scope, fileHandle, navigate])

  const { setProjectOpen } = projects
  useEffect(() => {
    if (workspaceId) setProjectOpen(workspaceId, true)
  }, [workspaceId, setProjectOpen])

  useEffect(() => {
    if (!settings && !activeId && focusComposer.current && !drawerOpen) composerRef.current?.focus()
  }, [settings, activeId, workspaceId, drawerOpen, composerRef])

  function startChat(id: string | null, target?: Source) {
    focusComposer.current = true
    setDrawerOpen(false)
    onNew(id, target)
  }

  function projectCreated(id: string, target: Source) {
    focusComposer.current = true
    setDrawerOpen(false)
    onCreated(id, target)
  }

  async function deleteSession(id: string, owner: Library) {
    await owner.chat.deleteSession(id)
    setDeletedId(owner.account.scope + ":" + id)
    if (owner === current && id === activeId) setDrawerOpen(false)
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

  const sidebarProps = { history, activeId, projects, defaultEnvironment, chatFilter, setChatFilter,
    composerRef, onSettings, onProjectFiles: openProjectFiles,
    onCreated: projectCreated, onNew: startChat, onDelete: deleteSession }
  return (
    <Dialog.Root open={drawerOpen} onOpenChange={open => {
      setDrawerOpen(open)
      if (open) { focusComposer.current = false; for (const item of libraries) void item.chat.history.refresh() }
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
